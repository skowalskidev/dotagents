#!/usr/bin/env python3
"""Adds the link a reply forgot, while Claude Code shows it (MessageDisplay `displayContent`, display only).

Simon, 2026-12-23: "you're still not providing links alywas". Asking the agent for a second reply costs a turn and
refusing one stalls it, so the text on screen is completed instead: `#123` becomes a link into the repository the session
works in, a ticket key one into the tracker named by `ticketUrls` in the untracked identity file, and reply words such as
`merge 123` get the link behind them; "PR 123", every number of "PRs 123, 124 and 125"
and a pushed commit of that repository are linked too. Code, quotes and existing links stay as they are. A number the repository has not reached yet belongs to another one and stays bare.
Any failure shows the original. The saved text of a reply never holds these links, so each batch notes what it linked
(`shown_path`): counting bare numbers in the saved text alone called 17 fine replies of 24 Dec 2026 wrong.
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLAIN_PR = re.compile(r"\b(PRs?|pull request)\s+(\d{3,6})\b(?![\w/:.-]*\d)", re.I)
# "PRs 1200, 1201 and 1202" or "PRs 1200-1205": every number is one. After a single "PR 1200 and 300 users" only the first.
_NUMBER = r"(?:\[#?\d{3,6}\]\([^()\s]+\)|#?[1-9]\d{2,5}(?!\w|[.:]\d))"
_BETWEEN = r"\s*(?:,\s*(?:and|or|&)\s|[,&+/–-]|\b(?:and|or|to|through)\b)\s*"
PR_LIST = re.compile(rf"\b(?:PRs|pull requests)\s+{_NUMBER}(?:{_BETWEEN}{_NUMBER})+", re.I)
COMMIT = re.compile(r"(?<![\w/.#=@-])(?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{7,40}(?![\w/-])")
NEWEST_S = 6 * 3600   # how long the newest number of a repository is trusted
AHEAD = 100           # numbers opened since that read
GIT_S = 1.0           # all commit lookups of one batch together; later commits stay bare, the other links still show
FENCE_LINE = re.compile(r"^[ \t]*(`{3,}|~{3,})")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tickets():
    try:
        path = os.environ.get("AGENT_IDENTITY_FILE") or HERE.parent / "identity.local.json"
        return json.loads(Path(path).read_text()).get("ticketUrls") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def url_of(token, slug, trackers):
    """The page of one reference, or '' when nothing says where it lives."""
    if "#" in token:
        repo, number = token.split("#")
        repo = repo or slug
        # One or two digits are more often a step or a rank than a PR of a repository this old.
        return f"https://github.com/{repo}/pull/{number}" if repo.count("/") == 1 and len(number) > 2 else ""
    base = trackers.get(token.split("-")[0])
    return base.rstrip("/") + "/" + token if base else ""


def newest_file(slug):
    folder = Path(os.environ.get("AGENT_LINK_STATE") or HERE.parent / "state" / "link-newest")
    return folder / (re.sub(r"[^\w.-]", "_", slug) + ".json")


def refresh_newest(slug):
    """`--newest <slug>`, apart from the reply: save the newest PR or issue number of a repository."""
    done = subprocess.run(["gh", "api", f"repos/{slug}/issues?state=all&sort=created&direction=desc&per_page=1", "--jq", ".[0].number"],
                          capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    path = newest_file(slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(done.stdout.strip() if done.returncode == 0 and done.stdout.strip().isdigit() else "")


def reached(slug, number):
    """False when this repository has no such number yet. Reads the saved newest one and never waits for GitHub."""
    path = newest_file(slug)
    try:
        saved, age = path.read_text().strip(), time.time() - path.stat().st_mtime
    except OSError:
        saved, age = "", NEWEST_S
    if age >= NEWEST_S and not os.environ.get("AGENT_LINK_OFFLINE"):
        subprocess.Popen([sys.executable, __file__, "--newest", slug], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    return not saved.isdigit() or int(number) <= int(saved) + AHEAD


def commit_url(sha, slug, cwd, until):
    """The page of a commit this checkout knows and a remote branch holds, else ''."""
    def git(*args):
        left = until - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(args, 0)
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=left).stdout.strip()
    try:
        full = git("rev-parse", "--verify", "--quiet", sha + "^{commit}")
        pushed = full and git("for-each-ref", "--count=1", "--format=x", "--contains", full, "refs/remotes/origin")
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return f"https://github.com/{slug}/commit/{full}" if pushed and slug.count("/") == 1 else ""


def outside(text, kept, change):
    """`change` applied to the text between the parts `kept` matches; those stay exactly as written."""
    out, end = [], 0
    for m in kept.finditer(text):
        out += [change(text[end:m.start()]), m.group()]
        end = m.end()
    return "".join(out) + change(text[end:])


def linked(text, slug, trackers, guard, cwd, until):
    """One stretch of text outside code fences."""
    found = {t: url_of(t, slug, trackers) for t in guard.bare_references(text)
             if "#" not in t or not t.startswith("#") or reached(slug, t[1:])}
    urls = {t.split("#")[-1] if "#" in t else t: u for t, u in found.items() if u}
    links = re.compile("|".join(p.pattern for p in (guard.MD_LINK, guard.AUTOLINK, guard.BARE_URL)), re.I | re.S)
    code = re.compile("|".join(p.pattern for p in (guard.INLINE, guard.AUTOLINK, guard.BARE_URL)), re.I | re.S)
    def references(part):
        return guard.transform_references(part, urls)[0].replace(guard.UNAVAILABLE, "") if urls else part
    def one(m, number):
        page = reached(slug, number) and url_of("#" + number, slug, trackers)
        return f"[{m.group()}]({page})" if page else m.group()
    def several(m):
        return outside(m.group(), guard.MD_LINK, lambda rest: re.sub(
            r"(?:(?:PRs|pull requests)\s+)?#?(\d{3,6})\b", lambda n: one(n, n[1]), rest, flags=re.I)) if m["list"] else m.group()
    lists = re.compile("|".join((f"(?P<list>{PR_LIST.pattern})", guard.INLINE.pattern, links.pattern)), re.I | re.S)
    def plain(part):
        part = PLAIN_PR.sub(lambda m: one(m, m[2]), part)
        return outside(part, links, lambda rest: COMMIT.sub(commit, rest))
    def commit(m):
        page = commit_url(m.group().strip("`"), slug, cwd, until)
        return f"[{m.group()}]({page})" if page else m.group()
    in_code = re.compile("`" + COMMIT.pattern + "`")
    def line_of(line):
        if guard.BLOCKQUOTE.match(line):
            return line
        line = lists.sub(several, line)
        line = outside(line, links, lambda part: in_code.sub(commit, part))
        line = outside(line, code, references)
        return outside(line, code, plain)
    text = "".join(map(line_of, text.splitlines(keepends=True)))
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if guard.BLOCKQUOTE.match(line):
            continue
        seen = re.findall(r"[a-z][a-z0-9+.-]*://[^\s<>()\[\]]+", line, re.I)
        def behind(m):
            words = m.group().strip("` ")
            numbers = guard.ITEM_NUMBER.findall(words) if guard.REPLY_ITEM.match(words) else []
            new = [(n, url_of("#" + n, slug, trackers)) for n in dict.fromkeys(numbers)
                   if reached(slug, n) and not any(guard.covers(u, "#" + n, False) for u in seen)]
            seen.extend(u for _, u in new if u)
            links = ", ".join(f"[#{n}]({u})" for n, u in new if u)
            return m.group() + (f" ({links})" if links else "")
        lines[i] = guard.CODE_SPAN.sub(behind, line)
    return "".join(lines)


def outside_code(text, fence, change):
    """(changed text, the fence still open after it); `fence` is the marker left open by an earlier batch."""
    out, plain = [], []
    def flush():
        if plain:
            out.append(change("".join(plain)))
            plain.clear()
    for line in text.splitlines(keepends=True):
        mark = FENCE_LINE.match(line)
        if fence:
            out.append(line)
            if mark and mark[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif mark:
            flush()
            out.append(line)
            fence = mark[1]
        else:
            plain.append(line)
    flush()
    return "".join(out), fence


def shown_path():
    log = os.environ.get("AGENT_ORCHESTRATOR_LOG") or HERE.parent / "state" / "orchestrator-log.jsonl"  # as bin/orchestrator_log.py
    return Path(log).with_name("links-shown.jsonl")


def note_shown(payload, before, after, guard):
    """One row: when, which chat, which numbers and tickets got their link. No words. The text is shown by then."""
    added = sorted(set(guard.bare_references(before)) - set(guard.bare_references(after)))
    if added and payload.get("session_id"):
        path = shown_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as fh:
            fh.write(json.dumps({"at": round(time.time()), "chat": payload["session_id"], "linked": added}) + "\n")


def state_file(message):
    folder = Path(tempfile.gettempdir()) / f"agents-link-display-{os.getuid()}"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / re.sub(r"[^\w-]", "", message)[:64]


def shown(text, cwd):
    """A whole reply as he sees it: the text with every link the display adds."""
    guard = load("bare_reference_guard", HERE.parent / "bin/reference_links.py")
    slug = load("monitoring_only", HERE.parent / "bin" / "monitoring_only.py").origin_slug(cwd)
    until = time.monotonic() + GIT_S
    return outside_code(text, "", lambda part: linked(part, slug, tickets(), guard, cwd, until))[0]


def check():
    """Manual draft check: show added links, name references still bare, or print ok."""
    text = sys.stdin.read()
    new = shown(text, os.getcwd())
    guard = load("bare_reference_guard", HERE.parent / "bin/reference_links.py")
    missing = guard.bare_references(new)
    print(guard.advice(missing) if new == text and missing else "ok" if new == text else new)


def main():
    payload = json.loads(sys.stdin.read())
    sys.path.insert(0, str(HERE.parent / 'bin'))
    from agent_door import reader
    if reader(payload=payload, budget_s=.025) == 'agent':
        return
    text, message = payload.get("delta") or "", str(payload.get("message_id") or "")
    state = state_file(message)
    fence = state.read_text() if payload.get("index") and state.is_file() else ""
    guard = load("bare_reference_guard", HERE.parent / "bin/reference_links.py")
    cwd = payload.get("cwd") or os.getcwd()
    slug = load("monitoring_only", HERE.parent / "bin" / "monitoring_only.py").origin_slug(cwd)
    until = time.monotonic() + GIT_S
    new, fence = outside_code(text, fence, lambda part: linked(part, slug, tickets(), guard, cwd, until))
    if fence and not payload.get("final"):
        for old in state.parent.iterdir():  # a message cut off inside a code block never closes its own file
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink(missing_ok=True)
        state.write_text(fence)
    else:
        state.unlink(missing_ok=True)
    if new != text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "MessageDisplay", "displayContent": new}}), flush=True)
        note_shown(payload, text, new, guard)


if __name__ == "__main__":
    try:
        refresh_newest(sys.argv[2]) if sys.argv[1:2] == ["--newest"] else check() if sys.argv[1:] == ["--check"] else main()
    except Exception as exc:  # the original text is shown; the reason goes to the debug output
        print(f"link-display: {type(exc).__name__}: {exc}", file=sys.stderr)
