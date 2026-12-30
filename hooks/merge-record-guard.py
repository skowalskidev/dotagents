#!/usr/bin/env python3
"""
A merge reads the record of its check: a PASS on exactly this commit goes through without a word.

PreToolUse (Bash). `gh pr merge` (also --auto and the merge queue), the pull request merge call of `gh api` or curl, the API merge
of a branch into main, and the GraphQL merge and queue calls pass only when bin/merge_record.py holds, for exactly the commit the command names, a PASS or
a FAIL whose every open row was left open on purpose. Otherwise one short text names the open rows and the one command that
records the result or the decision. The record is first completed with what the
other machines hold for the commit (at most 5 s, never one he put to rest), beside a PASS here too; the newest result of all of
them counts, and one that gave no answer is named. Only when all of that lets the merge through, a program of its own asks the config database what
machines recorded that were not read here: that can hold the merge, and whatever breaks or takes too long there leaves the answer as it was.
His own signed order for the pull request carries the merge past a missing or open record: one row `merge-note`, one line, and
an open row for the area that runs the checks. Only changed files of money, access or data still hold it, with a seen failure or an
open finding; missing evidence and the name of a row never do. An alert says so when there is no result at all, and when a walk or a
regression table records a FAIL. An order counts for the repository it names,
from whichever project he typed it in, and waits only for what a record says (decision_ledger.order_waits). Each hold on his
order leaves a row `merge-order-held` and a row due now for the config lead, which closes once the merge is seen. merge_record.HIS_ORDER_HOLDS set to False makes
each of these holds a note and an alert. Only repositories whose pull requests are followed or checked here are judged
(obligations.product_inventories, or a row in the record). GitHub is asked one thing at most, the changed files of a pull request
he ordered merged, before money, access or data may hold it.
It replaces the check of a worker's "ready: merge #N" message (10 Dec 2026), which read one wording in one place: its cases,
a BLOCKED record, a PASS below the branch's tier, no record because CI was red, no commit named, are held at the merge now.
WHY: 25 Dec 2026, 27 of 34 merges carried no check on the merged commit; no guard of a command asked for one.

PreToolUse (Bash, Agent, Task and Codex's own names) and the prompt (`merge-record-guard.py context`) also carry quiet advice
on a wait for another pull request to merge first; it never denies. So does main joined into an open pull request, or its CI started,
before his logged merge word (bin/refresh_merges.py `early`).

`ssh`, `hc run`, `hc exec`, `bash -c`, `eval` and the like are read like the command itself. A repository or number behind a
`$` is refused: write it out, as is one git cannot name the folder's origin for in ORIGIN seconds. NOT seen: a merge inside a script file, an alias, a program (`python3 -c`), a heredoc fed to a
shell, a push straight to main, an address that is one variable, a GraphQL file that cannot be read here in a command that never says merge, the web page.
A command that is no merge costs one text search. All reads together end after 10 s, and after 12 s whatever hangs is cut off and
tried once more. The answer is a decision then too: too slow, not refused, with a row `merge-record-late`. A write waits WAIT seconds in all for another program's lock,
then the answer says what was not written: a guard the host stops gives no answer, and the merge passes. A record that cannot be read holds the merge, but never
one he ordered; malformed hook input passes. A crash in here, a part that exits included, lets the merge through and leaves one row `merge-record-crash`, which the daily count (bin/ask_audit.py) names. A hold that already stands when it crashes stays a hold.
"""

import contextlib
import importlib.util
import json
import os
import re
import shlex
import signal
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIN = HERE.parent / "bin"
LIMIT, LAST = 10, 12  # seconds, for each try: all reads outside this program together, and the end of the try whatever hangs
TRIES = 2  # a try that ends with no answer is made again; the guard is stopped at 30
WAIT, AFTER = 2, 1  # seconds all writes together wait for another program's lock, and what writing a row may take after LAST
ORIGIN = 2  # seconds git has to say which repository a folder is
MAYBE = re.compile(r"\bmerges?\b|(?:enqueue|merge)PullRequest|enablePullRequestAutoMerge|graphql")
API_MERGE = re.compile(r"(?:^|/)repos/(.+?)/pulls/([^/\s]+)/merge/?$")
API_BRANCH = re.compile(r"(?:^|/)repos/(.+?)/merges/?$")
OWN_REPO = re.compile(r"\{owner\}|:owner\b")  # gh writes the folder's own repository there
UNKNOWN = re.compile(r"[$`\x00]|\{\}")  # what only the shell fills in: a variable, a substitution, xargs' {}
GRAPHQL_MERGE = re.compile(r"\b(?:enqueuePullRequest|mergePullRequest|enablePullRequestAutoMerge)\b")
PULL_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
SHA = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")
TAKES_VALUE = {"-R", "--repo", "--match-head-commit", "-b", "--body", "-F", "--body-file", "-t", "--subject", "-A", "--author-email"}
SSH_VALUE, HC_VALUE = set("BbcDEeFIiJLlmOoPpQRSWw"), {"--name", "--cwd", "--on", "--label", "--parent", "--timeout", "--env"}


def hc_texts(command: str) -> list:
    """The TEXT argument of every `hc send` in the command, as the shell would pass it."""
    try:
        words = shlex.split(command, posix=True)
    except ValueError:
        return []
    texts = []
    for i, w in enumerate(words[:-1]):
        if (w == "hc" or w.endswith("/hc")) and words[i + 1] == "send":
            args, j = [], i + 2
            while j < len(words) and words[j] not in ("&&", "||", ";", "|"):
                if words[j] in ("--if", "--timeout"):
                    j += 2
                    continue
                if not words[j].startswith("--"):
                    args.append(words[j])
                j += 1
            if len(args) >= 2:
                texts.append(" ".join(args[1:]))
    return texts


def slug(value):
    return re.sub(r"^(?:https?://)?(?:www\.)?github\.com/", "", value).removesuffix(".git").strip("/")


def gh_merge(words):
    """{pr, repo, head} of one `gh pr merge`, or None. `gh pr -R o/n merge` is the same command."""
    found, plain, i = {"pr": "", "repo": "", "head": ""}, [], 1
    while i < len(words):
        short = re.match(r"-[dmrs]*[RbFtA]", words[i])  # `-Ro/shop`, `-sR o/shop`
        if short:
            words = words[:i] + [short[0][:1] + short[0][-1]] + ([words[i][short.end():].removeprefix("=")] if words[i][short.end():] else []) + words[i + 1:]
        name, eq, value = words[i].partition("=")
        if name in TAKES_VALUE and words[i].startswith("-"):
            if not eq:
                i += 1
                value = words[i] if i < len(words) else ""
            if name in ("-R", "--repo"):
                found["repo"] = slug(value)
            elif name == "--match-head-commit":
                found["head"] = value.lower() if SHA.fullmatch(value.lower()) else ""
        elif words[i] in ("--disable-auto", "--help", "-h"):
            return None
        elif not words[i].startswith("-"):
            plain.append(words[i])
        i += 1
    if plain[:2] != ["pr", "merge"]:
        return None
    if len(plain) > 2:
        url = PULL_URL.search(plain[2])
        if url:
            found.update(repo=url[1], pr=url[2])
        elif plain[2].lstrip("#").isdecimal() or UNKNOWN.search(plain[2]):
            found["pr"] = plain[2].lstrip("#")
    return found


def query_file(words, cwd, command):
    """The text of the file a GraphQL call reads its query from. One that cannot be read here counts by what the whole command
    says, and as a merge when that names one."""
    text = ""
    for i, word in enumerate(words):
        name = words[i + 1] if word == "--input" and i + 1 < len(words) else re.sub(r"^(?:-[dF]|[^@]*=)?@", "", word) if "@" in word else ""
        if not name or name == word:
            continue
        try:
            if name == "-" or UNKNOWN.search(name) or cwd is None:
                raise OSError
            with open(os.path.join(cwd, os.path.expanduser(name)), encoding="utf-8", errors="replace") as fh:
                text += " " + fh.read(200_000)
        except OSError:
            text += " " + (command if GRAPHQL_MERGE.search(command) else "mergePullRequest" if re.search(r"merge|enqueue", command, re.I) else "")
    return text


def api_merge(words, cwd, command):
    """{pr, repo, head} of a merge through the API, or None. The same address read with GET only asks whether it is merged."""
    text = " ".join(words[1:])
    if any("graphql" in w for w in words[1:]):
        text += query_file(words[1:], cwd, command)
    head = SHA.search(text)
    head = head[0] if head else ""
    if GRAPHQL_MERGE.search(text):
        return {"pr": "", "repo": "", "head": head, "any": True}
    for word in words[1:]:
        hit = API_MERGE.search(word)
        if hit and re.search(r"(?:^|\s)(?:-X\s*|--method[ =]|--request[ =])[\"']?PUT\b", text, re.I):
            return {"pr": hit[2], "repo": "" if OWN_REPO.search(hit[1]) else hit[1], "head": head}
        hit = API_BRANCH.search(word)
        base = re.search(r"\bbase[\"']?\s*[=:]\s*[\"']?([\w./-]+)", text)
        if hit and (not base or base[1] in ("main", "master")):  # into another branch it only brings that one up to date
            return {"pr": "", "repo": "" if OWN_REPO.search(hit[1]) else hit[1], "head": head}
    return None


def carried(P, words, cwd):
    """(what `ssh` or `hc run|exec` runs, its folder or None on another machine), else (None, cwd). `hc run` takes one line for a
    shell or a program with its arguments; the task text of a template or an agent is an argument, no command."""
    base = os.path.basename(words[0]) if words else ""
    if base == "ssh":
        i = 1
        while i < len(words) and words[i].startswith("-"):
            i += 2 if words[i][-1] in SSH_VALUE and not set(words[i][1:-1]) & SSH_VALUE else 1
        return P.parse(" ".join(words[i + 1:])), None
    if base == "hc" and words[1:2] in (["run"], ["exec"]):
        i = 2
        while i < len(words) and words[i].startswith("-"):
            if words[i].split("=")[0] == "--on":
                cwd = None
            i += 2 if words[i] in HC_VALUE else 1
        rest = words[i:]
        if len(rest) == 1:
            return P.parse(rest[0]), cwd
        cmd = P.Cmd()
        cmd.words = [(w, True) for w in rest]
        return [cmd], cwd
    return None, cwd


def merges(P, cmds, cwd, command="", depth=0, find=None):
    """Every merge the command would run, with the folder it runs in (None on another machine). Text that only mentions one is no
    command. `find(words, cwd)` looks for something else than a merge in the same commands."""
    out = []
    for cmd in cmds:
        texts = cmd.texts()
        words = P.effective(texts)[0]
        if words and os.path.basename(words[0]) not in ("gh", "curl", "ssh", "hc") and texts and os.path.basename(texts[0]) in P.WRAPPERS:
            at = next((i for i, w in enumerate(words) if os.path.basename(w) in ("gh", "curl", "ssh", "hc")), None)
            words = words[at:] if at is not None else words  # `timeout 60s gh ...`, `xargs -I {} gh ...`
        base = os.path.basename(words[0]) if words else ""
        if base == "cd" and len(words) > 1 and cwd is not None:
            cwd = os.path.normpath(os.path.join(cwd, os.path.expanduser(words[1])))
        found = find(words, cwd) if find else gh_merge(words) if base == "gh" and "api" not in words[1:2] else api_merge(words, cwd, command) if base in ("gh", "curl") else None
        if found:
            named = next((t[len("GH_REPO="):] for t in texts if t.startswith("GH_REPO=")), "")
            out.append({"cwd": cwd, **found, "repo": found["repo"] or slug(named)})
        body = P.shell_body(words)
        inner, there = carried(P, words, cwd)
        for group, where in ([(P.parse(body), cwd)] if body else []) + ([(inner, there)] if inner else []) + [(g, cwd) for g in cmd.substs]:
            out += merges(P, group, where, command, depth + 1, find) if depth < 6 else []
    return out


def too_early(command, cwd):
    """One line for each open pull request this command takes main into, or starts the CI of, before his merge word. Advice only."""
    if not re.search(r"\bgit\b|\bgh\b", command) or not re.search(r"\b(?:main|master)\b|update-branch|\bready\b|\bworkflow\b", command):
        return []
    sys.path.insert(0, str(BIN))
    import refresh_merges
    P = load("secret_echo_guard", HERE / "secret-echo-guard.py")
    todo = merges(P, P.parse(command), cwd, command, find=refresh_merges.started)
    return list(dict.fromkeys(filter(None, map(refresh_merges.early, todo[:2]))))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def feature_gap(found, merge):
    """A clause he accepted after the PASS can undo it while the commit stays: read the current list again, where the branch is
    checked out here at this commit. Elsewhere it cannot be read, and the PASS stands."""
    import feature_criteria
    import subprocess
    branch = next((r["branch"] for r in reversed(found) if r.get("branch") and r["head"] == merge["head"]), "")
    try:
        root = feature_criteria.git(merge["cwd"], "rev-parse", "--show-toplevel")
        if not branch or feature_criteria.git(feature_criteria.checkout(root, branch), "rev-parse", "HEAD") != merge["head"]:
            return ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    try:
        feature_criteria.check(Path(root), branch=branch, head=merge["head"])
    except ValueError as exc:
        return f"Feature criteria: {exc}"
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def origin_of(folder):
    """owner/name of the folder's origin on GitHub, "" for a folder that has none, None when git does not say (too slow, an error):
    "none" would read as "nobody follows it", and the merge would pass."""
    import monitoring_only
    import subprocess
    try:
        got = subprocess.run(["git", "-C", str(folder), "remote", "get-url", "origin"], capture_output=True, text=True, timeout=ORIGIN,
                             env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    if got.returncode == 0:
        return monitoring_only.repo_slug(got.stdout)
    return "" if "No such remote" in got.stderr or "not a git repository" in got.stderr else None


def named(merge, found, broken):
    """(repository, number, commit) of a merge this guard judges, or the text that ends it here: "" for one nobody follows."""
    import merge_record
    repo, pr, head = merge["repo"], merge["pr"], merge["head"]
    here = merge["cwd"] is not None
    how = "Write the number and repository out: `gh pr merge <number> -R <owner/name> --match-head-commit <full commit>`"
    write_out = "the command hides which pull request this is, so no check can be read for it. " + how
    if not repo and here and not merge.get("any"):
        repo = origin_of(merge["cwd"])
        if repo is None:
            return "git did not say which repository this folder belongs to, so no check can be read for it. " + how
    if not merge.get("any") and (UNKNOWN.search(repo) or not repo and not here):
        return write_out
    mine = merge_record.about(found, repo, pr, head) if head else []
    number = pr or next((str(r["pr"]) for r in mine if r.get("pr")), "")
    # a GraphQL merge names a commit and no repository: the record of that commit does
    if said := merge_record.his_stop(repo or next((r["repo"] for r in mine if r.get("repo")), ""), number, merge["cwd"]):
        return f"#{number or '?'}: {said}"
    if not merge.get("any") and not broken and not mine and not any((r.get("repo") or "").casefold() == repo.casefold() for r in found):
        import obligations
        if not repo or not any(d["repo"].casefold() == repo.casefold() for d in obligations.product_inventories(merge_record.path().parent)):
            return ""
    if UNKNOWN.search(pr):
        return write_out
    repo = repo or next((r["repo"] for r in mine if r.get("repo")), "<owner/name>")
    pr = pr or next((str(r["pr"]) for r in mine if r.get("pr")), "<number>")
    if not head:
        last = next((r["head"] for r in reversed(found) if str(r.get("pr")) == pr and (r.get("repo") or "").casefold() == repo.casefold()), "<full commit>")
        return (f"#{pr}: the command names no commit, so no check can be read for it. Merge with "
                f"`gh pr merge {pr} -R {repo} --match-head-commit {last}` (newest commit checked here)")
    return repo, pr, head


def verdict(merge, found, repo, pr, head, unread, until, broken, by=""):
    """(why this merge waits or "", what his order carries past it or None, what his order did not carry or None), from what was read.
    `by`: the machines whose FAIL came from the database alone."""
    import merge_record
    import obligations
    number, short = pr if pr.isdecimal() else "", f"#{pr} at {head[:12]}"
    late = merge_record.not_read(unread)
    passed, open_ = (False, [broken]) if broken else merge_record.judge(found, repo, number, head)
    gap = feature_gap(merge_record.about(found, repo, number, head), merge) if passed and merge["cwd"] is not None else ""
    followed = [d["root"] for d in obligations.product_inventories(merge_record.path().parent) if d["repo"].casefold() == repo.casefold()]
    folders = list(dict.fromkeys(f for f in [merge["cwd"], *followed] if f and os.path.isdir(f)))
    if time := merge_record.his_order(repo, number, head, folders, passed).time:  # his "not before" holds a passed commit too
        return f"{short}: it waits for {time}", None, None
    if passed and not gap:
        quiet = merge_record.silent(repo, unread) if unread else {}
        return "", dict(pr=number, passed=quiet) if quiet else None, None
    open_ = [gap] if gap else open_
    his = merge_record.with_his_order(found, repo, number, head, open_, folders, passed, until)
    kept = dict(repo=repo, pr=number, head=head, order=his.order, reason=his.why or f"it waits until a record shows: {his.waits}", files=his.files) if his.order else None
    ends = ending(by, repo, pr, head, open_, found) if by else ""
    if his.why and merge_record.HIS_ORDER_HOLDS:
        return f"{short}: his order {his.order} stands, but {his.why}{ends and '. ' + ends}{late}", None, kept
    if his.order and not his.waits:
        return "", dict(repo=repo, pr=number, head=head, order=his.order, note=his.note, unread=unread, folders=folders,
                        alert="; ".join(filter(None, (his.why and "it would have been held, " + his.why, his.alert)))), None
    waits = f". His order {his.order} counts once a record shows: {his.waits}" if his.waits else ""
    if broken:
        return f"{short}: {broken}{waits}", None, kept
    if gap:
        return f"{short}: {gap}. Prove it on this commit, then run its gate again{waits}", None, kept
    if not open_:
        return f"{short} has no check result. Record one: `python3 ~/.agents/bin/pr-landing-gate.py --repo {repo} --pr {pr}`{late}{waits}", None, kept
    rest = f"{short}, open: {'; '.join(t[:110] for t in open_[:6])}{f' and {len(open_) - 6} more' if len(open_) > 6 else ''}. "
    if by:
        return f"{rest}{ends}{late}{waits}", None, kept
    return (rest +
            f"Finish them and run the check again, or the Orchestrator records the decision to leave them (never money, access, data or what failed): "
            f"`python3 ~/.agents/bin/merge_record.py waive --repo {repo} --pr {pr} --head {head} --why \"<reason>\"`{late}{waits}"), None, kept


def ending(by, repo, pr, head, open_, found):
    """What ends a hold that stands on another machine's result alone: the program that records the same kind of row, run here."""
    stages = [t for t in open_ if t.startswith(("Stages:", "Tier:"))]
    branch = next((r["branch"] for r in reversed(found) if r.get("branch") and r["head"] == head), "<branch>")
    run = ([f"`python3 ~/.agents/bin/pr-landing-gate.py --repo {repo} --pr {pr}`"] if len(stages) < len(open_) else []) \
        + ([f"`~/.agents/hooks/intent-ledger.sh gate {branch} {head} PASS <tier>`"] if stages else [])
    return (f"Recorded on {by}, whose own record was not read here. A decision taken there to leave a row open does not count on this machine. "
            f"Finish the rows; a newer result recorded here ends this: {' and '.join(run)}")


def both(first, also):
    """One answer of the judgement by the files, which lets the merge through, and the one with the database: a hold stands, and of two notes on his order nothing is lost."""
    if also[0] or "order" not in (also[1] or {}):
        return also if also[0] else first
    if "order" not in (first[1] or {}):
        return also
    alerts = [part for one in (also, first) for part in one[1]["alert"].split("; ") if part]
    return "", {**also[1], "note": list(dict.fromkeys(also[1]["note"] + first[1]["note"])), "alert": "; ".join(dict.fromkeys(alerts))}, None


def held(command, cwd, notes=None, said=None, early=lambda: None):
    """The reasons this command may not merge yet. `notes` takes what his order carries past the merge, and `said` the reasons as
    soon as they stand, before anything is written down. `early`: what else has to be read before the database is asked."""
    notes = [] if notes is None else notes
    if not MAYBE.search(command) or not re.search(r"\bgh\b|\bcurl\b", command):
        return []
    P = load("secret_echo_guard", HERE / "secret-echo-guard.py")
    todo = merges(P, P.parse(command), cwd, command)
    if not todo:
        return []
    sys.path.insert(0, str(BIN))
    import merge_record
    until, broken, began = merge_record.Until(LIMIT), "", time.monotonic()
    try:
        found = merge_record.rows()
    except OSError as exc:
        found, broken = [], f"the record of checks cannot be read ({type(exc).__name__}): {merge_record.path()}"
    asked = [named(m, found, broken) for m in todo]
    look = {}
    for one in asked if not broken else ():
        if not isinstance(one, str) and "/" in one[0] and not one[0].startswith("<"):
            look.setdefault(one[0], []).append((one[1] if one[1].isdecimal() else "", one[2]))  # the last run may have been on another machine
    unwritten = []
    unread = merge_record.elsewhere(look, until.left(5), unwritten) if look else {}
    found = merge_record.rows() if look else found
    if unwritten:  # results this record could not be written with still count for this merge
        found = merge_record.with_far(found, unwritten) or found
    def judged(pair):
        merge, one = pair
        return (one, None, None) if isinstance(one, str) else verdict(merge, found, *one, unread.get(one[0], {}), until, broken)
    if len(todo) == 1:
        answers = [judged((todo[0], asked[0]))]
    else:  # each may read its changed files, so all at the same time
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(8)
        try:
            answers = list(pool.map(judged, zip(todo, asked)))
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    asked_it = look and not any(w for w, _, _ in answers)
    if asked_it:
        early()
        answers = beside(merge_record, look, todo, asked, answers, unread, until, notes)
    why, carried_on, kept = [w for w, _, _ in answers if w], [c for _, c, _ in answers if c and "order" in c], [k for _, _, k in answers if k]
    notes += [f"#{c['pr']} passes by the record of this machine{merge_record.not_read(c['passed'])}" for _, c, _ in answers if c and "passed" in c]
    notes += [f"#{c['pr']} merges on his order {c['order']}. " + (f"ALERT: {c['alert'][:600]}. " if c["alert"] else "")
              + f"Still open: {'; '.join(t[:110] for t in c['note'][:6])}{merge_record.not_read(c['unread'])}. "
              "Noted; the area that runs the checks finishes them after the merge" for c in carried_on]
    if said is not None and (why or not asked_it):  # its seconds are not to turn a hold for want of time into a pass: what runs out of time below holds
        said[:] = [why]
    if not why:
        notes += list(dict.fromkeys(filter(None, (merge_record.old_stops(one[0], merge["cwd"])
                                                  for merge, one in zip(todo, asked) if not isinstance(one, str)))))
    for c in carried_on:
        merge_record.leave_note(**c)
    for k in kept:
        merge_record.leave_held(**k, seconds=time.monotonic() - began)
    slow = [(one, unread[one[0]]) for (w, _, _), one in zip(answers, asked) if w and not isinstance(one, str) and unread.get(one[0])]
    for (repo, pr, head), names in slow:
        if any("no answer in" in reason for reason in names.values()):
            left_behind(merge_record, repo, pr, head, names)
    return why


DATABASE = "the config database"
SPARE = 2  # seconds between its end and the last moment for an answer
HUNG = []


def beside(merge_record, look, todo, asked, answers, unread, until, notes):
    """The answers once more with what the config database holds of other machines. Called only when the files let every merge of the command
    through and everything else is read, so nothing that breaks or hangs in here can lose a hold (28 Dec 2026: it did, four times). It ends SPARE seconds
    before the alarm of hook() and gives the alarm back, so what comes after is still held to an answer in time."""
    left = signal.getitimer(signal.ITIMER_REAL)[0]
    if left and left < SPARE + 1:
        notes.append(f"not read: {DATABASE} (no time left)")
        return answers
    if left:
        signal.setitimer(signal.ITIMER_REAL, left - SPARE)
    try:
        far, away = from_database(merge_record, look, until.left(3))
        soon = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 300))
        ahead = sorted({r["from"] for rows in far.values() for r in rows if (r.get("at") or "") > soon})
        notes += [f"not read: {DATABASE} (a result of {name} is dated in the future, its clock is wrong)" for name in ahead]
        far = {repo: [r for r in rows if (r.get("at") or "") <= soon] for repo, rows in far.items()}
        notes += [f"not read: {DATABASE} ({why})" for why in dict.fromkeys(away.values())]
        found, out = merge_record.rows(), []
        for merge, one, first in zip(todo, asked, answers):
            if isinstance(one, str):  # a repository nobody follows: the others of the same command are still asked for
                out.append(first)
                continue
            repo, pr, head = one
            theirs = merge_record.about(far.get(repo, []), repo, pr if pr.isdecimal() else "", head)
            more = merge_record.with_far(found, theirs)
            new = [r for r in theirs if r in more and r not in found]
            by = sorted({r["from"] for r in new if r["result"] == "FAIL"} or {r["from"] for r in new})
            out.append(both(first, verdict(merge, more, repo, pr, head, unread.get(repo, {}), until, "", ", ".join(by))) if more else first)
        return out
    except (Exception, SystemExit, Late) as exc:
        HUNG.extend([exc] if isinstance(exc, Late) else [])
        notes.append(f"not read: {DATABASE} ({type(exc).__name__}: {' '.join(str(exc).split())[-160:]})")
        return answers
    finally:
        if left:
            signal.setitimer(signal.ITIMER_REAL, signal.getitimer(signal.ITIMER_REAL)[0] + SPARE)


def from_database(merge_record, wanted, limit):
    """What bin/merge_record.py in_database() gives, from a program of its own: git and psql below it end with it when the time is over."""
    import subprocess
    import tempfile
    with tempfile.TemporaryFile() as out:  # no pipe: a program below that lives on would keep it open
        child = subprocess.Popen([sys.executable, merge_record.__file__, "far", json.dumps(wanted)],
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            child.wait(limit)
        except BaseException as exc:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(0.2)
            if isinstance(exc, subprocess.TimeoutExpired):
                raise TimeoutError(f"no answer in {limit:.1f} s") from None
            raise
        out.seek(0)
        got = json.loads(out.read() or "{}")
    return got["far"], got["away"]


def left_behind(merge_record, repo, pr, head, names):
    """One row for a merge held while a machine gave no answer in time."""
    try:
        merge_record.add({"event": "merge-record-late", "repo": repo, "pr": pr, "commit": head, "unread": names})
    except OSError:
        pass


def crashed(command, cwd, exc, event="merge-record-crash"):
    """One row for a merge nobody could judge, or that took too long. Written without bin/merge_record.py, which may be what broke."""
    try:
        sys.path.insert(0, str(BIN))
        import monitoring_only
        import orchestrator_log
        repo = re.search(r"(?:-R|--repo|GH_REPO)[ =]*[\"']?(?:https://)?(?:github\.com/)?([\w.-]+/[\w.-]+)|repos/([\w.-]+/[\w.-]+)/(?:pulls/|merges\b)"
                         r"|github\.com/([\w.-]+/[\w.-]+)/pull/", command)
        pr = re.search(r"/pulls?/(\d+)", command) or re.search(r"\bmerge\b[^;&|]*?\s#?(\d+)(?=\s|$)", command)
        orchestrator_log._append([{"at": orchestrator_log._now(), "event": event, "error": type(exc).__name__,
                                   "repo": next(filter(None, repo.groups())) if repo else monitoring_only.origin_slug(cwd) or "",
                                   "pr": pr[1] if pr else ""}], str(Path(orchestrator_log.log_path()).with_name("landing-gates.jsonl")))
    except (Exception, SystemExit):
        pass


def impatient(command):
    """bin/orchestrator_log.py, its writes in this program waiting WAIT seconds in all for another program's lock, else None:
    a command without these words writes nothing. A write that waits past LAST gets the guard stopped, and then the merge passes."""
    if not re.search(r"\b(?:gh|git|curl)\b", command):
        return None
    try:
        sys.path.insert(0, str(BIN))
        import orchestrator_log
    except (Exception, SystemExit):  # what needs it fails by itself, and says so
        return None
    orchestrator_log.LOCK_WAIT = WAIT
    orchestrator_log.MISSED.clear()
    return orchestrator_log


def dependency_wait_advice(text: str) -> str:
    """Advisory only: local text cannot prove live approval or queue status."""
    pattern = r"\bwait(?:ing)?\s+(?:for|on)\s+#(\d+)\s+to\s+(?:merge|land)\b"
    found = sorted({m.group(1) for m in re.finditer(pattern, text, re.I)
                    if not re.search(r"(?:never|don't|don’t|do not)\s+$", text[:m.start()], re.I)})
    if not found:
        return ""
    prs = ", ".join("#" + n for n in found)
    return (f"Dependency wait advisory ({prs}): check the dependency's current approval/queue status. "
            "If approved or queued, merge its head and main into the dependent branch now, adapt, test "
            "and push; enqueue in dependency order under existing merge authority. Re-merge a changed "
            "dependency head. Only wait for an undecided design, naming its unresolved decision "
            "(references/git-pr-deploy.md § Stacked PRs verify in parallel).")


def answer(event, **said):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, **said}}))


class Late(BaseException):
    """The last moment for an answer. No `except Exception` on the way may swallow it."""


def too_late(*_):
    raise Late(f"{LAST} s")


def done(late):
    """After a hang the answer is out, and nothing left running may keep this program."""
    if late:
        sys.stdout.flush()
        os._exit(0)
    return 0


def hook() -> int:
    try:
        payload = json.load(sys.stdin)
        tool, data = payload.get("tool_name"), payload.get("tool_input") or {}
        command = str(data.get("command") or data.get("cmd") or "")
    except Exception:
        return 0
    texts, notes = [], []
    if tool in {"Bash", "exec_command"}:
        cwd, said, late = str(payload.get("cwd") or os.getcwd()), [], False
        log = impatient(command)
        before = signal.signal(signal.SIGALRM, too_late), signal.setitimer(signal.ITIMER_REAL, LAST)
        read = []

        def early():
            if not read:
                notes.extend(too_early(command, cwd))
                read.append(True)
        try:
            for left in reversed(range(TRIES)):
                HUNG.clear()
                try:
                    why = held(command, cwd, notes, said, early)
                    if not why and not read:
                        said[:] = []
                        early()
                    break
                except Late:
                    if said or not left:
                        raise
                    late = True  # what hung may still run beside the next try
                    notes.clear()
                    read.clear()
                    signal.setitimer(signal.ITIMER_REAL, LAST)
            late = late or bool(HUNG)
        except Late as exc:  # something that has no limit of its own hangs: the answer stands, or the merge waits
            late = True
            why = said[0] if said else [f"Too slow, not refused: it could not be judged in {LAST} s, tried {TRIES} times. Run the same command again"]
            signal.setitimer(signal.ITIMER_REAL, AFTER)  # the alarm is used up, and this row must not hang either
            with contextlib.suppress(Late):
                crashed(command, cwd, exc, "merge-record-late")
        except (Exception, SystemExit) as exc:
            why = said[0] if said else []  # a hold that stands already is not lost by what breaks behind it
            with contextlib.suppress(Late):
                crashed(command, cwd, exc)
            if not why:
                if isinstance(exc, SystemExit):  # its code could be read as this guard's own answer
                    raise RuntimeError(f"a part of the guard stopped: {exc}") from exc
                raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, *before[1])
            signal.signal(signal.SIGALRM, before[0] or signal.SIG_DFL)
            if log:
                log.LOCK_WAIT = None
        if log and log.MISSED:
            missed = (f"Not written: {', '.join(dict.fromkeys(os.path.basename(p) for p in log.MISSED))} stayed locked by another "
                      "program, so a row of this guard is missing there. The answer itself stands")
            why, notes = ([*why, missed], notes) if why else (why, [*notes, missed])
        if why:
            answer("PreToolUse", permissionDecision="deny", permissionDecisionReason="Merge held. " + "\n".join(why) + ".")
            return done(late)
        texts = hc_texts(command) if "hc" in command else []
    elif tool in {"Agent", "Task", "spawn_agent"}:
        texts = [str(data.get("prompt") or data.get("message") or "")]
    advice = "\n".join(notes + [dependency_wait_advice("\n".join(texts))]).strip()
    if advice:
        answer("PreToolUse", additionalContext=advice)
    return done(tool in {"Bash", "exec_command"} and late)


def last_assistant_text(path: str) -> str:
    """The text of the transcript's last main-chain assistant message, or "", read from the file's end through
    bin/transcript_index.py (references/session-performance.md § Transcript index: no whole-transcript read in a
    hook; a 136 MB transcript took 15.6 s at Stop)."""
    if not path:
        return ""
    try:
        spec = importlib.util.spec_from_file_location("_transcript_index", HERE.parent / "bin" / "transcript_index.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.last_assistant_text(path, "\n")
    except Exception:
        return ""


def context() -> int:
    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError):
        return 0
    if (not isinstance(payload, dict) or payload.get("hook_event_name") not in ("UserPromptSubmit", "SessionStart")
            or os.environ.get("AGENT_DELEGATED_WORKER") == "1"):
        return 0
    previous = (str(payload.get("last_assistant_message") or "")
                or last_assistant_text(str(payload.get("transcript_path") or "")))
    advice = dependency_wait_advice(previous)
    sys.path.insert(0, str(BIN))
    import obligations
    text = obligations.quiet_context(obligations._root(payload.get("cwd")),
        str(payload.get("session_id") or ""), "dependency-wait", [advice] if advice else [])
    if text:
        answer(payload["hook_event_name"], additionalContext=text)
    return 0


if __name__ == "__main__":
    sys.exit(context() if sys.argv[1:2] == ["context"] else hook())
