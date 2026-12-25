#!/usr/bin/env python3
"""
A merge reads the record of its check: a PASS on exactly this commit goes through without a word.

PreToolUse (Bash). `gh pr merge` (also --auto and the merge queue), the pull request merge call of `gh api` or curl, and the
GraphQL merge and queue calls pass only when bin/merge_record.py holds, for exactly the commit the command names, a PASS or
a FAIL whose every open row was left open on purpose. Otherwise one short text names the open rows and the one command that
records the result or the decision. A record without a PASS is first completed with what the other machines hold for the commit
(at most 5 s, never one he put to rest); the newest result of all of them counts, and one that was not read is named.
His own signed order for the pull request carries the merge past a missing or open record: one row `merge-note`, one line, and
an open row for the area that runs the checks. Money, access and data still hold it: a seen failure there, or, when the changed
files touch them, no result or an open row of that kind. Only repositories whose pull requests are followed or checked here are judged
(obligations.product_inventories, or a row in the record). GitHub is asked one thing at most, the changed files of a pull request
he ordered merged, before money, access or data may hold it.
It replaces the check of a worker's "ready: merge #N" message (10 Dec 2026), which read one wording in one place: its cases,
a BLOCKED record, a PASS below the branch's tier, no record because CI was red, no commit named, are held at the merge now.
WHY: 25 Dec 2026, 27 of 34 merges carried no check on the merged commit; no guard of a command asked for one.

PreToolUse (Bash, Agent, Task and Codex's own names) and the prompt (`merge-record-guard.py context`) also carry quiet advice
on a wait for another pull request to merge first; it never denies.

`ssh`, `hc run`, `hc exec`, `bash -c`, `eval` and the like are read like the command itself. A repository or number behind a
`$` is refused: write it out. NOT seen: a merge inside a script file, an alias, a program (`python3 -c`), a heredoc fed to a
shell, an address that is one variable, a GraphQL file that cannot be read here in a command that never says merge, the web page.
A command that is no merge costs one text search. A record that cannot be read holds the merge; malformed hook input passes. A crash
in here lets the merge through and leaves one row `merge-record-crash`, which the daily count (bin/ask_audit.py) names.
"""

import importlib.util
import json
import os
import re
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIN = HERE.parent / "bin"
MAYBE = re.compile(r"\bmerge\b|(?:enqueue|merge)PullRequest|enablePullRequestAutoMerge|graphql")
API_MERGE = re.compile(r"(?:^|/)repos/(.+?)/pulls/([^/\s]+)/merge/?$")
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
            return {"pr": hit[2], "repo": "" if "{owner}" in hit[1] else hit[1], "head": head}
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


def merges(P, cmds, cwd, command="", depth=0):
    """Every merge the command would run, with the folder it runs in (None on another machine). Text that only mentions one is no
    command."""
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
        found = gh_merge(words) if base == "gh" and "api" not in words[1:2] else api_merge(words, cwd, command) if base in ("gh", "curl") else None
        if found:
            named = next((t[len("GH_REPO="):] for t in texts if t.startswith("GH_REPO=")), "")
            out.append({**found, "repo": found["repo"] or slug(named), "cwd": cwd})
        body = P.shell_body(words)
        inner, there = carried(P, words, cwd)
        for group, where in ([(P.parse(body), cwd)] if body else []) + ([(inner, there)] if inner else []) + [(g, cwd) for g in cmd.substs]:
            out += merges(P, group, where, command, depth + 1) if depth < 6 else []
    return out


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


def on_his_order(found, repo, pr, head, open_, unread, cwd):
    """(why it waits all the same, the note) of a merge he ordered himself; (None, "") without such an order."""
    import merge_record
    import obligations
    followed = [d["root"] for d in obligations.product_inventories(merge_record.path().parent) if d["repo"].casefold() == repo.casefold()]
    folders = list(dict.fromkeys(f for f in [cwd, *followed] if f and os.path.isdir(f)))
    order, why, note = merge_record.with_his_order(found, repo, pr, head, open_, folders)
    if not order:
        return None, ""
    if why:
        return f"#{pr} at {head[:12]}: his order {order} stands, but {why}{merge_record.not_read(unread)}", ""
    merge_record.leave_note(repo, pr, head, order, note, unread, folders)
    return "", (f"#{pr} merges on his order {order}. Still open: {'; '.join(t[:110] for t in note[:6])}{merge_record.not_read(unread)}. "
                "Noted; the area that runs the checks finishes them after the merge")


def problem(merge, found, notes):
    """Why this merge waits, in one short text, or "". What his order carries past the merge goes into `notes`."""
    import merge_record
    import monitoring_only
    repo, pr, head = merge["repo"], merge["pr"], merge["head"]
    here = merge["cwd"] is not None
    repo = repo or ("" if merge.get("any") or not here else monitoring_only.origin_slug(merge["cwd"]))
    write_out = ("the command hides which pull request this is, so no check can be read for it. Write the number and repository out: "
                 "`gh pr merge <number> -R <owner/name> --match-head-commit <full commit>`")
    if not merge.get("any") and (UNKNOWN.search(repo) or not repo and not here):
        return write_out
    mine = merge_record.about(found, repo, pr, head) if head else []
    if not merge.get("any") and not mine and not any((r.get("repo") or "").casefold() == repo.casefold() for r in found):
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
    number, unread = pr if pr.isdecimal() else "", {}
    passed, open_ = merge_record.judge(found, repo, number, head)
    if not passed and "/" in repo:  # the last run may have been on another machine
        unread = merge_record.elsewhere(repo, [(number, head)])
        found = merge_record.rows()
        mine = merge_record.about(found, repo, number, head)
        passed, open_ = merge_record.judge(found, repo, number, head)
    record = "python3 ~/.agents/bin/merge_record.py"
    where = f"--repo {repo} --pr {pr} --head {head}"
    if passed:
        gap = feature_gap(mine, merge) if here else ""
        if not gap:
            return ""
        open_ = [gap]
    waits, note = on_his_order(found, repo, number, head, open_, unread, merge["cwd"])
    if waits is not None:
        notes += [note] if note else []
        return waits
    if passed:
        return f"#{pr} at {head[:12]}: {gap}. Prove it on this commit, then run its gate again"
    if not open_:
        return (f"#{pr} at {head[:12]} has no check result. Record one: `python3 ~/.agents/bin/pr-landing-gate.py --repo {repo} --pr {pr}`"
                + merge_record.not_read(unread))
    return (f"#{pr} at {head[:12]}, open: {'; '.join(t[:110] for t in open_[:6])}{f' and {len(open_) - 6} more' if len(open_) > 6 else ''}. "
            f"Finish them and run the check again, or the Orchestrator records the decision to leave them (never money, access, data or what failed): "
            f"`{record} waive {where} --why \"<reason>\"`{merge_record.not_read(unread)}")


def held(command, cwd, notes=None):
    """The reasons this command may not merge yet. `notes` takes what his order carries past the merge."""
    notes = [] if notes is None else notes
    if not MAYBE.search(command) or not re.search(r"\bgh\b|\bcurl\b", command):
        return []
    P = load("secret_echo_guard", HERE / "secret-echo-guard.py")
    todo = merges(P, P.parse(command), cwd, command)
    if not todo:
        return []
    sys.path.insert(0, str(BIN))
    import merge_record
    try:
        found = merge_record.rows()
    except OSError as exc:
        return [f"the record of checks cannot be read ({type(exc).__name__}): {merge_record.path()}"]
    return [why for why in (problem(m, found, notes) for m in todo) if why]


def crashed(command, cwd, exc):
    """One row for a merge nobody could judge. Written without bin/merge_record.py, which may be what broke."""
    try:
        sys.path.insert(0, str(BIN))
        import monitoring_only
        import orchestrator_log
        repo = re.search(r"(?:-R|--repo|GH_REPO)[ =]*[\"']?(?:https://)?(?:github\.com/)?([\w.-]+/[\w.-]+)|repos/([\w.-]+/[\w.-]+)/pulls/"
                         r"|github\.com/([\w.-]+/[\w.-]+)/pull/", command)
        pr = re.search(r"/pulls?/(\d+)", command) or re.search(r"\bmerge\b[^;&|]*?\s#?(\d+)(?=\s|$)", command)
        orchestrator_log._append([{"at": orchestrator_log._now(), "event": "merge-record-crash", "error": type(exc).__name__,
                                   "repo": next(filter(None, repo.groups())) if repo else monitoring_only.origin_slug(cwd) or "",
                                   "pr": pr[1] if pr else ""}], str(Path(orchestrator_log.log_path()).with_name("landing-gates.jsonl")))
    except Exception:
        pass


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


def hook() -> int:
    try:
        payload = json.load(sys.stdin)
        tool, data = payload.get("tool_name"), payload.get("tool_input") or {}
        command = str(data.get("command") or data.get("cmd") or "")
    except Exception:
        return 0
    texts, notes = [], []
    if tool in {"Bash", "exec_command"}:
        cwd = str(payload.get("cwd") or os.getcwd())
        try:
            why = held(command, cwd, notes)
        except Exception as exc:
            crashed(command, cwd, exc)
            raise
        if why:
            answer("PreToolUse", permissionDecision="deny", permissionDecisionReason="Merge held. " + "\n".join(why) + ".")
            return 0
        texts = hc_texts(command) if "hc" in command else []
    elif tool in {"Agent", "Task", "spawn_agent"}:
        texts = [str(data.get("prompt") or data.get("message") or "")]
    advice = "\n".join(notes + [dependency_wait_advice("\n".join(texts))]).strip()
    if advice:
        answer("PreToolUse", additionalContext=advice)
    return 0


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
