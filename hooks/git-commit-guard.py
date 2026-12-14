#!/usr/bin/env python3
"""
PreToolUse Bash guard for the two irreversible git actions an agent can take without Simon:

  1. Merging or enqueueing a PR into the remote default branch: `gh pr merge` (auto-merge included),
     or a merge, enqueue or auto-merge sent through the API (gh api, curl, wget, httpie).
  2. Pushing straight to the remote default branch.

Everything else runs: reads, PR create/edit/comment, dequeue and `--disable-auto`, commits, and any
text that only MENTIONS those commands (a heredoc body, a note, a quoted string, file content). The
guard lexes the command the way the shell will run it and judges only commands that execute, with
wrappers, `bash -c`, eval, command substitutions, gh and git aliases and stdin a shell reads as code
unwrapped. A command word built at run time beside a merge word, or a shell reading code it cannot
see (a pipe, a built string) that names a merge, is denied.

A merge passes on one of these paths, in this order:
  - a monitoring-only PR at its bar (monitoring_merge; references/git-pr-deploy.md § Monitoring-only
    changes), whoever wrote it: this session's bar PASS, or a gate owner's PASS at standard or above. No message
    is read.
  - a monitoring bot's own PR that also touches product paths (bot_fix_merge): the overlay's botPrs author
    and branch prefix, every check green, CLEAN, squash, pinned head, and a PASS gate record at its tier on
    that head: this session's, or one the guard itself reads from a gateOwners machine's ledger
    (hc file read --on). No message is read.
  - a PR on one of Simon's own personal tooling repos (bin/public_repo_scan.py SCANNED_REPOS) at its bar
    (own_repo_merge; references/git-pr-deploy.md § Stated merges): own PR, CLEAN, pinned head, scan and
    tests passed on that head, no typed hold. No merge word or stated line is needed.
  - Simon's standing order (standing_order): his newest explicit typed order naming #N ("merge #1877 and #1735",
    "merge if ready <url>", explicit_order) or the decision ledger's pending or queued decision for it, with no
    later typed hold. A merge run that only queued never spends it: a merge-queue ejection leaves it standing.
    It is checked FIRST, with no model call. It carries across new heads made by this config's own agents (author
    or committer is the gh account) once the pinned new head has green CI and a gate PASS, plus "conditions met:"
    entries for conditions beyond the bar (order_at_head); a commit by anyone else, or a later typed hold or
    retraction, voids it. The Haiku judge never overrules it. A merge word naming no PR ("merge v") binds nothing.
  - Simon's own words, one deterministic rule (words_allow), no model call: among every message he typed
    in the session, the newest that orders #N merged (a present-tense merge verb, not negated, not a question,
    naming #N, or a referent such as "both" or "it" in an imperative aimed at it while the message answers a hand-back that asked a
    merge word for #N under its PR status block's Needs your ok group, Action needed line or an end-block
    numbered step) with no later
    message holding merges. The hand-back only resolves the referent: his words still give the order.
    When any of his messages mentions merging, naming or answering for #N, or holds, the shared Haiku step
    (bin/haiku_judge.py, kind merge-order) reads those messages and its verdict decides (judged_merge); the
    keyword rule above is the prefilter and, when no verdict comes back, the fallback.
Only user turns of the transcript count; a peer envelope, a harness block, a tool answer and a
delegated worker's brief never do: the Haiku step sees only that typed text. There is no override flag.

A default-branch push needs AGENT_ALLOW_MAIN_COMMIT set to 1 in the session's starting environment
AND Simon's typed "push" this turn (a message with a push word goes to the Haiku step, kind push-order,
which decides whether it orders the push; the keyword rule is the fallback). In the ~/.agents config repo a push to main passes instead when
bin/config-land-check.py verified every pushed head and it fast-forwards the remote.

It fails open on malformed input that names no merge or push; a crash or stall on a command that
might merge declines.
"""

import datetime
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, unquote

MAX_DEPTH = 6
SYNTAX = {"!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "time", "coproc",
          "noglob", "nocorrect", "-", "function"}
ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
WRAPPERS = {"sudo", "doas", "env", "command", "builtin", "exec", "nohup", "nice", "timeout", "gtimeout",
            "stdbuf", "caffeinate", "xargs", "watch"}
WRAPPER_VALUE_OPTS = {"-u", "-g", "-n", "-I", "-J", "-P", "-d", "-L", "-s", "-k", "-a", "-E", "-C", "-t", "-i",
                      "--user", "--group", "--unset", "--max-args", "--max-procs", "--delimiter", "--signal",
                      "--kill-after", "--interval", "--chdir"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
SHELL_C_RE = re.compile(r"^-[a-zA-Z]*c[a-zA-Z]*$")
INTERPRETER_RE = re.compile(r"(?:python|pypy|node|deno|bun|perl|ruby|php)[\d.]*")
GH_COMMANDS = {"auth", "browse", "codespace", "discussion", "gist", "issue", "org", "pr", "project", "release",
               "repo", "cache", "run", "workflow", "alias", "api", "attestation", "completion", "config",
               "copilot", "extension", "ext", "gpg-key", "label", "licenses", "preview", "ruleset", "search",
               "secret", "ssh-key", "status", "variable", "help", "version", "skill", "stack", "agent-task",
               "--version", "--help", "-h"}
GIT_COMMON = set("""add am apply archive bisect blame branch bundle cat-file check-attr check-ignore checkout
cherry cherry-pick clean clone commit commit-tree config count-objects describe diff diff-tree difftool fetch
for-each-ref format-patch fsck gc grep hash-object help init lfs log ls-files ls-remote ls-tree maintenance merge
merge-base merge-file merge-tree mergetool mv name-rev notes pull push range-diff read-tree rebase reflog remote
repack replace rerere reset restore rev-list rev-parse revert rm shortlog show show-branch show-ref
sparse-checkout stash status submodule switch symbolic-ref tag update-index update-ref var verify-commit version
whatchanged worktree write-tree""".split())
# A merge, enqueue or auto-merge mutation, a branch merge into a base, and REST endpoints that merge a PR,
# merge a branch or move a default branch.
MERGE_MUTATION_RE = re.compile(r"\b(?:mergePullRequest|enqueuePullRequest|enablePullRequestAutoMerge|mergeBranch)\b",
                               re.I)
MERGE_PATH_RE = re.compile(r"/pulls/[^/]+/merge/?$|/merges/?$|/git/refs/heads/(?:main|master)/?$", re.I)
# What an opaque piece of code (piped into a shell, a built string, an unparsable command) must not name.
OPAQUE_HIT_RE = re.compile(r"\bgh\b[\s\S]*\bmerge\b|\bgit\b[\s\S]*\bpush\b[\s\S]*\b(?:main|master)\b|"
                           r"pulls/\S+/merge|" + MERGE_MUTATION_RE.pattern, re.I)
QUICK_RE = re.compile(r"gh|git|curl|wget|http|xh|merge|push|graphql|eval|python|node|perl|ruby|deno|bun|php", re.I)



def _content_text(content):
    """bin/transcript_index.py content_text: text blocks only, never a screenshot's base64 (2026-12-12)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_guard_transcript_index", os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "bin", "transcript_index.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.content_text(content)

def plain(text: str) -> str:
    """text as the shell joins it, quotes and backslashes dropped: `'g'h`, `me''rge` and `g\\h` read plainly."""
    return re.sub(r"['\"\\]", "", text)


# ---------------------------------------------------------------- the shell lexer

class Unparsable(Exception):
    pass


class Word:
    __slots__ = ("text", "dyn", "quoted")

    def __init__(self, text: str, dyn: bool = False, quoted: bool = False):
        self.text, self.dyn, self.quoted = text, dyn, quoted


class Cmd:
    """One simple command: its words, its stdin sources (heredoc, here-string, `<` file) and whether
    a pipe feeds it."""

    def __init__(self, piped: bool = False):
        self.words, self.stdin, self.piped = [], [], piped


def _close_paren(s: str, i: int) -> int:
    """Index of the `)` closing the `(` just before i, skipping quotes and nested parens."""
    depth, n = 1, len(s)
    while i < n:
        ch = s[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise Unparsable("unclosed quote")
            i = j + 1
            continue
        if ch == '"':
            i = _dq(s, i + 1, '"', 0)[2]
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise Unparsable("unclosed parenthesis")


def _dollar(s: str, i: int, depth: int) -> tuple:
    """(text, dynamic, next index, commands it runs) for an expansion starting at s[i] (`$` or a backquote)."""
    n = len(s)
    if s[i] == "`":
        j, buf = i + 1, []
        while j < n and s[j] != "`":
            if s[j] == "\\" and j + 1 < n:
                j += 1
            buf.append(s[j])
            j += 1
        if j >= n:
            raise Unparsable("unclosed backquote")
        return "\x00", True, j + 1, lex("".join(buf), depth + 1)
    nxt = s[i + 1] if i + 1 < n else ""
    if s.startswith("$((", i):
        return "0", True, _close_paren(s, i + 2) + 1, []
    if nxt == "(":
        j = _close_paren(s, i + 2)
        return "\x00", True, j + 1, lex(s[i + 2:j], depth + 1)
    if nxt == "{":
        j = s.find("}", i + 2)
        if j < 0:
            raise Unparsable("unclosed ${")
        return "\x00", True, j + 1, []
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*|[@*#?$!0-9-]", s[i + 1:])
    if m:
        return "\x00", True, i + 1 + m.end(), []
    return "$", False, i + 1, []


def _dq(s: str, i: int, stop, depth: int) -> tuple:
    """(text, dynamic, next index, commands it runs) for double-quoted text from i up to `stop` (None: to the
    end, as an unquoted heredoc body expands)."""
    out, dyn, subs, n = [], False, [], len(s)
    while i < n:
        ch = s[i]
        if stop and ch == stop:
            return "".join(out), dyn, i + 1, subs
        if ch == "\\" and i + 1 < n:
            if s[i + 1] in '"\\$`':
                out.append(s[i + 1])
            elif s[i + 1] != "\n":
                out.append(ch + s[i + 1])
            i += 2
            continue
        if ch in "$`":
            text, d, i, sub = _dollar(s, i, depth)
            out.append(text)
            dyn, subs = dyn or d, subs + sub
            continue
        out.append(ch)
        i += 1
    if stop:
        raise Unparsable("unclosed double quote")
    return "".join(out), dyn, i, subs


REDIRECT_OPS = ("&>>", "&>", "<<<", "<<-", "<<", "<>", "<&", ">>", ">&", ">|", "<", ">")


def lex(s: str, depth: int = 0) -> list:
    """Every simple command the text runs, in order, the commands inside $(...), backquotes and <(...)
    included. Quoted text and heredoc bodies are data of their command; an unquoted heredoc body is read
    only for the substitutions it runs."""
    if depth > MAX_DEPTH:
        raise Unparsable("nested too deep")
    cmds, n = [], len(s)
    st = {"cur": Cmd(), "buf": [], "dyn": False, "quoted": False, "inword": False, "target": None}
    pending = []

    def flush():
        if not st["inword"]:
            return
        w = Word("".join(st["buf"]), st["dyn"], st["quoted"])
        target, cur = st["target"], st["cur"]
        if target is None:
            cur.words.append(w)
        elif target in ("<<", "<<-"):
            pending.append((cur, w.text, w.quoted, target == "<<-"))
        elif target == "<<<":
            cur.stdin.append(("string", w.text, w.dyn))
        elif target == "<":
            cur.stdin.append(("file", w.text, w.dyn))
        st.update(buf=[], dyn=False, quoted=False, inword=False, target=None)

    def end(sep: str):
        flush()
        st["target"] = None
        cur = st["cur"]
        if cur.words or cur.stdin:
            cmds.append(cur)
        st["cur"] = Cmd(piped=sep in ("|", "|&"))

    def word(text: str, dyn: bool = False, quoted: bool = False):
        st["buf"].append(text)
        st["dyn"] = st["dyn"] or dyn
        st["quoted"] = st["quoted"] or quoted
        st["inword"] = True

    i = 0
    while i < n:
        ch = s[i]
        if ch == "\\":
            if s.startswith("\\\n", i):
                i += 2
                continue
            word(s[i + 1:i + 2], quoted=True)
            i += 2
            continue
        if ch == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise Unparsable("unclosed single quote")
            word(s[i + 1:j], quoted=True)
            i = j + 1
            continue
        if ch == '"':
            text, d, i, subs = _dq(s, i + 1, '"', depth)
            cmds.extend(subs)
            word(text, d, True)
            continue
        if s.startswith("$'", i):  # ANSI-C quoting: its escapes are not decoded, so the word counts as built
            j = i + 2
            while j < n and s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            if j >= n:
                raise Unparsable("unclosed $'")
            word(s[i + 2:j], True, True)
            i = j + 1
            continue
        if ch in "$`":
            text, d, i, subs = _dollar(s, i, depth)
            cmds.extend(subs)
            word(text, d)
            continue
        if ch in "<>" and s.startswith("(", i + 1) and not st["inword"]:  # process substitution
            j = _close_paren(s, i + 2)
            cmds.extend(lex(s[i + 2:j], depth + 1))
            word("\x00", True)
            i = j + 1
            continue
        if ch == "#" and not st["inword"]:
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if ch in " \t\r":
            flush()
            i += 1
            continue
        if ch == "\n":
            end("\n")
            i += 1
            for cmd, delim, quoted_delim, dash in pending:  # heredoc bodies start on the next line
                lines = []
                while i < n:
                    j = s.find("\n", i)
                    j = n if j < 0 else j
                    line, i = s[i:j], j + 1
                    if (line.lstrip("\t") if dash else line) == delim:
                        break
                    lines.append(line)
                body = "\n".join(lines)
                dyn = False
                if not quoted_delim:
                    _, dyn, _, subs = _dq(body, 0, None, depth)
                    cmds.extend(subs)
                cmd.stdin.append(("heredoc", body, dyn))
            pending.clear()
            continue
        if ch in "<>" or s.startswith("&>", i):
            if st["inword"] and "".join(st["buf"]).isdigit() and not st["quoted"]:
                st.update(buf=[], inword=False)  # a file-descriptor number, not a word
            flush()
            op = next(o for o in REDIRECT_OPS if s.startswith(o, i))
            st["target"] = op if op in ("<<", "<<-", "<<<", "<") else ">"
            i += len(op)
            continue
        if ch in ";&|()":
            two = s[i:i + 2]
            if two in ("&&", "||", ";;", "|&"):
                end(two)
                i += 2
            else:
                end(ch)
                i += 1
            continue
        word(ch)
        i += 1
    end("")
    for cmd, _, _, _ in pending:  # a heredoc whose body never started: an empty body
        cmd.stdin.append(("heredoc", "", False))
    return cmds


# ---------------------------------------------------------------- shared helpers and the config repo

def _run(args, timeout=None, **kw):
    """subprocess.run in its own process group, killed whole on timeout: a grandchild holding the pipes
    (an awk under the ledger script, a gh credential helper) can no longer keep the hook past its own
    timeout, which would let the command run."""
    kw.pop("check", None)
    data = kw.pop("input", None)
    capture = kw.pop("capture_output", False)
    if capture:
        kw["stdout"], kw["stderr"] = subprocess.PIPE, subprocess.PIPE
    if data is not None:
        kw["stdin"] = subprocess.PIPE
    with subprocess.Popen(args, start_new_session=True, **kw) as proc:
        try:
            out, err = proc.communicate(input=data, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.communicate(timeout=1)
            raise
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


def session_id(payload: dict) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "", str(payload.get("session_id", ""))) or "unknown"


def _git(cwd: str, *args: str) -> str:
    try:
        r = subprocess.run(
            ["git", *args], cwd=cwd or None,
            capture_output=True, text=True, timeout=5,
        )
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def current_branch(cwd: str) -> str:
    return _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")


def is_config_repo(cwd: str) -> bool:
    """Recognize the canonical config and its worktrees by shared Git storage, not directory name."""
    canonical = os.path.expanduser("~/.agents")
    common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    config_common = _git(canonical, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return bool(common and config_common and
                os.path.realpath(common) == os.path.realpath(config_common))


DEFAULT_BRANCHES = {"main", "master"}

# Written by bin/config-land-check.py into the config repo's shared Git directory, so every worktree
# of that repo reads the same record. It lists head shas that passed the land checks.
LAND_MARKER = "agent-config-land.json"

# Push options that cannot change WHAT lands. Anything else (force, delete, mirror, all, tags,
# no-verify, a push option) leaves the config push on the ordinary confirmation path.
SAFE_PUSH_OPTS = {"-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "--porcelain",
                  "--atomic", "--no-progress", "--progress"}

def land_verified(repo: str) -> set:
    common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return set()
    try:
        with open(os.path.join(common, LAND_MARKER), encoding="utf-8") as f:
            record = json.load(f)
        return {e["sha"] for e in record.get("verified", []) if isinstance(e, dict) and e.get("sha")}
    except Exception:
        return set()


def config_push_problem(repo: str, args: list) -> str:
    """Why this config-repo push may NOT land on main without a confirmation; "" when it may.

    Only a push that can change main is judged: branch pushes, deletions of task branches and the
    like pass as they did before.
    """
    opts = [a for a in args if a.startswith("-")]
    positional = [a for a in args if not a.startswith("-")]
    if {"--all", "--mirror"} & set(opts):
        return f"{'/'.join(sorted({'--all', '--mirror'} & set(opts)))} pushes main as a side effect"
    if {"-d", "--delete"} & set(opts):
        doomed = [ref.split("refs/heads/")[-1] for ref in positional[1:]]
        return "deleting main" if set(doomed) & DEFAULT_BRANCHES else ""
    remote = positional[0] if positional else ""
    pairs = []
    if len(positional) <= 1:
        # A bare push sends the current branch to its push destination, which may be main.
        dest = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{push}")
        branch = dest.split("/", 1)[1] if "/" in dest else current_branch(repo)
        remote = remote or (dest.split("/", 1)[0] if "/" in dest else "origin")
        pairs.append(("HEAD", branch))
    else:
        for spec in positional[1:]:
            src, _, dst = spec.partition(":")
            pairs.append((src, dst or src))
    strip = lambda ref: ref.lstrip("+")[len("refs/heads/"):] if ref.lstrip("+").startswith("refs/heads/") else ref.lstrip("+")
    pairs = [(src, strip(dst)) for src, dst in pairs if strip(dst) in DEFAULT_BRANCHES]
    if not pairs:
        return ""
    unsafe = [o for o in opts if o not in SAFE_PUSH_OPTS]
    if unsafe:
        return f"push option {unsafe[0]} is outside the automatic landing path"
    for src, _ in pairs:
        if src.startswith("+"):
            return f"forced refspec {src}"
        if not src:
            return "deleting main"
    verified = None
    for src, dst in pairs:
        sha = _git(repo, "rev-parse", "--verify", "--quiet", src + "^{commit}")
        if not sha:
            return f"cannot resolve {src}"
        verified = land_verified(repo) if verified is None else verified
        if sha not in verified:
            return (f"head {sha[:12]} has not passed bin/config-land-check.py "
                    "(contract suite, secret scan, reviewed diff)")
        tracking = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{dst}")
        if tracking and subprocess.run(
                ["git", "merge-base", "--is-ancestor", tracking, sha], cwd=repo,
                capture_output=True, timeout=5).returncode != 0:
            return f"head {sha[:12]} does not fast-forward {remote}/{dst}"
    return ""


# ---------------------------------------------------------------- what the commands do

class Scan:
    """Walks the commands a Bash input runs and records the guarded actions in order:
    ("merge", argv words, directory or None), ("push", git argv words, directory or None) and
    ("deny", reason). The directory follows a literal cd; one it cannot follow becomes None."""

    def __init__(self, raw: str, cwd: str):
        self.raw, self.cwd, self.actions, self.repo_env = raw, cwd, [], False

    def deny(self, reason: str):
        self.actions.append(("deny", reason))

    def opaque(self, what: str):
        """Code the guard cannot read runs here: deny only when the input names a merge or default push."""
        if OPAQUE_HIT_RE.search(plain(self.raw)):
            self.deny(f"{what}, so the merge or push it may run cannot be checked. Run it as a plain command")

    def text(self, text: str, depth: int):
        try:
            cmds = lex(text, depth)
        except Unparsable:
            return self.opaque("a nested command could not be parsed")
        for c in cmds:
            self.judge(c.words, c, depth)

    def judge(self, words: list, cmd: Cmd, depth: int = 0):
        if depth > MAX_DEPTH:
            return self.opaque("commands nest too deep")
        w = list(words)
        while w and ((w[0].text in SYNTAX and not w[0].quoted) or ASSIGN_RE.match(w[0].text)):
            self.repo_env = self.repo_env or bool(re.match(r"(?:GH_REPO|GH_HOST|GH_ENTERPRISE_TOKEN)\+?=", w[0].text))
            w = w[1:]
        if not w:
            return
        head, args = w[0], w[1:]
        if head.dyn or re.search(r"[*?\[]", head.text):
            if any(a.text == "merge" or MERGE_MUTATION_RE.search(a.text) or "/merge" in a.text for a in args):
                self.deny("the command word is built at run time beside a merge word, so what it runs cannot "
                          "be checked. Run `gh pr merge <number>` plainly")
            return
        name = os.path.basename(head.text)
        if name in WRAPPERS:
            return self.wrapper(name, args, cmd, depth)
        if name in SHELLS:
            return self.shell(args, cmd, depth)
        if name == "eval":
            if any(a.dyn for a in args):
                return self.opaque("eval runs a string built at run time")
            return self.text(" ".join(a.text for a in args), depth + 1)
        if name in ("export", "declare", "typeset", "local", "readonly"):
            self.repo_env = self.repo_env or any(re.match(r"(?:GH_REPO|GH_HOST|GH_ENTERPRISE_TOKEN)=", a.text)
                                                 for a in args)
            return
        if name == "alias" and any(re.search(r"\bgh\b", a.text) and re.search(r"merge|\bapi\b", a.text) for a in args):
            return self.deny("a shell alias that merges hides the merge. Run `gh pr merge <number>` plainly")
        if name == "find":
            return self.find_exec(args, cmd, depth)
        if INTERPRETER_RE.fullmatch(name):
            return self.interpreter(args, cmd)
        if name in ("cd", "pushd", "popd"):
            return self.cd(name, args, depth)
        if name == "git":
            return self.git(args, cmd, depth)
        if name == "gh":
            return self.gh(args, cmd, depth)
        if name in ("curl", "wget", "http", "https", "xh"):
            why = api_merge(name, args, cmd, self.raw)
            if why:
                self.deny(why)

    def wrapper(self, name: str, args: list, cmd: Cmd, depth: int):
        rest, placeholder = list(args), None
        if name == "command" and rest and rest[0].text in ("-v", "-V"):
            return  # prints where a command lives; runs nothing
        while rest and (rest[0].text.startswith("-") and rest[0].text != "--" or
                        (name == "env" and ASSIGN_RE.match(rest[0].text))):
            o = rest.pop(0)
            if ASSIGN_RE.match(o.text):
                self.repo_env = self.repo_env or bool(re.match(r"(?:GH_REPO|GH_HOST|GH_ENTERPRISE_TOKEN)=", o.text))
                continue
            if name == "env" and o.text in ("-S", "--split-string") and rest:
                return self.text(rest.pop(0).text + " " + " ".join(shlex.quote(a.text) for a in rest), depth + 1)
            if name == "xargs" and o.text in ("-I", "-J", "-i", "--replace") or o.text.startswith(("-I", "--replace=")):
                placeholder = (rest.pop(0).text if o.text in ("-I", "-J") and rest else
                               o.text.split("=", 1)[1] if "=" in o.text else o.text[2:] or "{}")
                continue
            if o.text in WRAPPER_VALUE_OPTS and rest:
                rest.pop(0)
        if rest and rest[0].text == "--":
            rest.pop(0)
        if name in ("timeout", "gtimeout", "nice") and rest and re.fullmatch(r"[\d.]+[smhd]?", rest[0].text):
            rest.pop(0)
        if name == "xargs":  # the command takes arguments from stdin, which the guard cannot read
            rest = [Word(a.text, True, a.quoted) if placeholder and placeholder in a.text else a for a in rest]
            rest.append(Word("\x00", True))
        self.judge(rest, cmd, depth + 1)

    def shell(self, args: list, cmd: Cmd, depth: int):
        i = 0
        while i < len(args):
            t = args[i].text
            if SHELL_C_RE.match(t):
                if i + 1 >= len(args):
                    return
                if args[i + 1].dyn:
                    return self.opaque("a shell runs a string built at run time")
                return self.text(args[i + 1].text, depth + 1)
            if t in ("-o", "+o", "-O", "+O"):
                i += 2
                continue
            if t.startswith(("-", "+")) and t not in ("-", "--"):
                i += 1
                continue
            break
        if i < len(args) and args[i].text not in ("-", "--"):
            return  # runs a script file: file content is not read (a residual: run merges plainly)
        for kind, text, dyn in cmd.stdin:
            if kind == "file":
                continue
            if dyn:
                self.opaque("a shell reads code with expansions from its stdin")
            self.text(text, depth + 1)
        if cmd.piped:
            self.opaque("a shell reads its commands from a pipe")

    def find_exec(self, args: list, cmd: Cmd, depth: int):
        texts = [a.text for a in args]
        for flag in ("-exec", "-execdir", "-ok", "-okdir"):
            if flag in texts:
                start = texts.index(flag) + 1
                end = next((k for k in range(start, len(texts)) if texts[k] in (";", "+")), len(texts))
                self.judge([Word(a.text, a.dyn or "{}" in a.text, a.quoted) for a in args[start:end]], cmd, depth + 1)

    def interpreter(self, args: list, cmd: Cmd):
        """A program given inline (-c, -e, or stdin) that starts gh to merge, or sends a merge request."""
        programs = [args[k + 1].text for k, a in enumerate(args[:-1]) if a.text in ("-c", "-e", "--eval", "-p", "-E")]
        if not any(not a.text.startswith("-") for a in args) or any(a.text == "-" for a in args):
            programs += [t for kind, t, _ in cmd.stdin if kind != "file"]
        for p in programs:
            launches = re.search(r"subprocess|os\.system|os\.exec|popen|spawn|execSync|execFile|child_process|"
                                 r"Deno\.Command|\bsystem\s*\(|`", p)
            sends = re.search(r"requests|urllib|http\.client|fetch\s*\(|axios|Net::HTTP|LWP|curl", p)
            if (launches and re.search(r"\bgh\b['\"\s,\]]+pr['\"\s,]+merge\b", p)) or (
                    sends and (MERGE_MUTATION_RE.search(p) or re.search(r"pulls/[^/\s'\"]+/merge", p))):
                return self.deny("an inline program starts a merge, which hides it from this guard. Run "
                                 "`gh pr merge <number>` plainly")

    def cd(self, name: str, args: list, depth: int):
        if name == "popd" or len(args) != 1 or args[0].dyn or args[0].text == "-" or not self.cwd:
            self.cwd = None
            return
        self.cwd = os.path.abspath(os.path.join(self.cwd, os.path.expanduser(args[0].text)))

    def git(self, args: list, cmd: Cmd, depth: int):
        where, i, config = self.cwd, 0, {}
        while i < len(args) and args[i].text.startswith("-"):
            o = args[i].text
            if o in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path") and i + 1 < len(args):
                value = args[i + 1]
                if o == "-C":
                    where = (os.path.abspath(os.path.join(where, os.path.expanduser(value.text)))
                             if where and not value.dyn else None)
                elif o == "-c":
                    key, _, val = value.text.partition("=")
                    config[key.lower()] = val
                elif o in ("--git-dir", "--work-tree"):
                    where = None
                i += 2
                continue
            if o.startswith(("--git-dir=", "--work-tree=")):
                where = None
            i += 1
        if i >= len(args):
            return
        sub, rest = args[i], args[i + 1:]
        if sub.dyn:
            if any(re.search(r"\b(?:main|master)\b", a.text) for a in rest):
                self.deny("the git subcommand is built at run time beside main/master. Run `git push` plainly")
            return
        if sub.text == "push":
            self.actions.append(("push", rest, where))
            return
        if sub.text in GIT_COMMON:
            return
        alias = config.get(f"alias.{sub.text.lower()}")
        if alias is None:
            try:
                p = subprocess.run(["git", "config", "--get", f"alias.{sub.text}"], cwd=where or self.cwd or None,
                                   capture_output=True, text=True, timeout=3)
                alias = p.stdout.strip() if p.returncode == 0 else ""
            except Exception:
                alias = ""
        if not alias:
            return
        tail = " ".join(shlex.quote(a.text) for a in rest)
        if alias.startswith("!"):
            return self.text(alias[1:] + " " + tail, depth + 1)
        self.text("git " + alias + " " + tail, depth + 1)

    def gh(self, args: list, cmd: Cmd, depth: int):
        if not args:
            return
        sub = args[0]
        if sub.dyn:
            if any(a.text == "merge" or MERGE_MUTATION_RE.search(a.text) for a in args[1:]):
                self.deny("the gh subcommand is built at run time beside a merge word. Run `gh pr merge <number>` plainly")
            return
        if sub.text == "pr":
            rest, moved = list(args[1:]), []
            while rest and rest[0].text.startswith("-"):  # `gh pr -R o/r merge 12`
                moved.append(rest.pop(0))
                if moved[-1].text in ("-R", "--repo") and rest:
                    moved.append(rest.pop(0))
            if rest and rest[0].dyn and any(a.text.isdigit() or a.dyn for a in rest[1:]):
                return self.deny("the gh pr subcommand is built at run time. Run `gh pr merge <number>` plainly")
            if rest and rest[0].text == "merge":
                self.actions.append(("merge", rest[1:] + moved, self.cwd))
            return
        if sub.text == "api":
            why = api_merge("gh", args[1:], cmd, self.raw)
            if why:
                self.deny(why)
            return
        if sub.text == "alias":
            if len(args) > 1 and args[1].text in ("set", "import") and any(
                    re.search(r"merge|\bapi\b", a.text) for a in args[2:]):
                self.deny("a gh alias that merges hides the merge. Run `gh pr merge <number>` plainly")
            return
        if sub.text in GH_COMMANDS or sub.text.startswith("-"):
            return
        try:  # an alias: `gh pm 12` for `pr merge`
            p = subprocess.run(["gh", "alias", "list"], capture_output=True, text=True, timeout=5)
            lines = p.stdout.splitlines() if p.returncode == 0 else []
        except Exception:
            lines = []
        aliases = {}
        for line in lines:
            k, _, v = line.partition(":")
            aliases[k.strip().strip("'\"")] = v.strip().strip("'\"")
        expansion = aliases.get(sub.text)
        if not expansion:
            return  # an extension, which merges only through its own code
        tail = " ".join(shlex.quote(a.text) for a in args[1:])
        if expansion.startswith("!"):
            return self.text(expansion[1:] + " " + tail, depth + 1)
        self.text("gh " + expansion + " " + tail, depth + 1)


def _read_file(path: str) -> str:
    try:
        with open(os.path.expanduser(path), encoding="utf-8", errors="replace") as f:
            return f.read(1_000_000)
    except Exception:
        return None


def _graphql_names_merge(query: str) -> bool:
    """A GraphQL document calls a merge, enqueue or auto-merge mutation; names inside its string literals and
    comments are data."""
    q = re.sub(r'"""[\s\S]*?"""|"(?:\\.|[^"\\])*"', '""', query or "")
    q = re.sub(r"#[^\n]*", "", q)
    return bool(MERGE_MUTATION_RE.search(q))


def _query_of(body: str) -> str:
    """The query of a JSON GraphQL body, or the body itself."""
    try:
        data = json.loads(body)
    except Exception:
        return body
    if isinstance(data, dict):
        return str(data.get("query", ""))
    if isinstance(data, list):
        return "\n".join(str(d.get("query", "")) for d in data if isinstance(d, dict))
    return body


def api_merge(client: str, args: list, cmd: Cmd, raw: str) -> str:
    """Why this API call merges, enqueues or auto-merges a PR, merges a branch or moves a default branch;
    "" when it does not. Only the call's own arguments and the body it sends are read; when those cannot be
    read (a variable, stdin from a pipe, a missing file), the whole input decides through OPAQUE_HIT_RE."""
    method, urls, bodies, queries, opaque = "", [], [], [], False
    stdin = [t for kind, t, d in cmd.stdin if kind != "file"]

    def source(value: str):
        """The text a `@file` or `-` value refers to; None when unreadable."""
        if value in ("@-", "-"):
            return "\n".join(stdin) if stdin and not cmd.piped else None
        return _read_file(value[1:]) if value.startswith("@") else value

    k, texts = 0, [a.text for a in args]
    while k < len(args):
        a, t = args[k], texts[k]
        name, eq, val = t.partition("=") if t.startswith("--") else (t, "", "")
        if client == "gh" and not t.startswith("--") and len(t) > 2 and t[:2] in ("-X", "-f", "-F", "-H"):
            name, val, eq = t[:2], t[2:].lstrip("="), "="
        needs_value = name in ("-X", "--method", "--request", "-f", "-F", "--field", "--raw-field", "-H", "--header",
                               "--input", "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json",
                               "-T", "--upload-file", "-K", "--config", "--post-data", "--post-file", "--body-data",
                               "--body-file", "--url") or name in (
            ("-q", "--jq", "-t", "--template", "-p", "--preview", "--hostname", "--cache") if client == "gh" else
            ("-o", "--output", "-u", "--user", "-A", "-e", "-w", "-m", "-b", "-c", "--connect-timeout", "--max-time"))
        if needs_value and not eq:
            if k + 1 >= len(args):
                break
            k += 1
            a, val = args[k], texts[k]
        if needs_value:
            if a.dyn:
                opaque = True
            if name in ("-X", "--method", "--request"):
                method = val.upper()
            elif name in ("-f", "-F", "--field", "--raw-field") and client == "gh":
                key, _, v = val.partition("=")
                got = source(v) if v.startswith("@") else v
                opaque = opaque or got is None
                if key == "query":
                    queries.append(got or "")
                bodies.append(got or "")
            elif name in ("-F",) and client == "curl":
                bodies.append(val)
            elif name in ("--input", "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json",
                          "--post-data", "--body-data", "--post-file", "--body-file", "-T", "--upload-file"):
                got = source(val if name not in ("--input", "--post-file", "--body-file", "-T", "--upload-file")
                             or val == "-" else "@" + val)
                opaque = opaque or got is None
                bodies.append(got or "")
                queries.append(_query_of(got or ""))
            elif name in ("-K", "--config"):
                opaque = True
            elif name in ("-H", "--header") and re.search(r"method-override", val, re.I):
                opaque = True
            elif name == "--url":
                urls.append(a)
        elif not t.startswith("-"):
            if client in ("http", "https", "xh") and not urls and re.fullmatch(r"GET|POST|PUT|PATCH|DELETE|HEAD", t):
                method = t
            elif client == "gh" or re.search(r"://|api\.github\.com|^/|graphql", t) and not urls:
                if client == "gh" and urls:
                    bodies.append(t)
                else:
                    urls.append(a)
            elif client in ("http", "https", "xh") and re.match(r"[^=:]+:?=", t):
                key, _, v = t.partition("=")
                bodies.append(v)
                if key.rstrip(":") == "query":
                    queries.append(v)
        k += 1
    if not method:
        method = "POST" if bodies else "GET"
    for u in urls:
        if u.dyn:
            opaque = True
        path = unquote(unquote(u.text)).split("?", 1)[0]
        path = re.sub(r"^[a-z]+://[^/]+", "", path)
        path = os.path.normpath("/" + path.lstrip("/")) if path else "/"
        if MERGE_PATH_RE.search(path) and method not in ("GET", "HEAD"):
            return ("a merge or default-branch write through the API bypasses the merge check. Use "
                    "`gh pr merge <number>`, one command per PR")
        if path.rstrip("/").endswith("graphql") and any(_graphql_names_merge(q) for q in queries + bodies):
            return ("a merge, enqueue or auto-merge mutation through the API bypasses the merge check. Use "
                    "`gh pr merge <number>`, one command per PR")
    if (opaque or cmd.piped and any(b in (None, "") for b in bodies)) and OPAQUE_HIT_RE.search(plain(raw)):
        return ("an API call whose target or body is built at run time sits beside a merge word, so it cannot "
                "be checked. Write the call out plainly, or use `gh pr merge <number>`")
    return ""


# ---------------------------------------------------------------- Simon's typed messages

def _entry(line: bytes):
    try:
        e = json.loads(line)
    except Exception:
        return None
    return e if isinstance(e, dict) else None


def part_text(parts) -> str:
    return " ".join(str(x.get("text", "")) for x in parts or [] if isinstance(x, dict) and x.get("type", "text") == "text")


# System text inside a prompt is never Simon's: harness blocks, a host's instructions, slash-command tags.
SYSTEM_BLOCK_RE = re.compile(r"<(system-reminder|task-notification|agent-message|cross-session-message|system_instruction"
                             r"|command-message|command-name|local-command-std(?:out|err)|bash-input|bash-std(?:out|err))"
                             r"\b[^>]*>[\s\S]*?</\1>", re.I)
# Pasted material: a fenced block, or a `>` quote line.
PASTED_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[\s\S]*?^[ \t]*\1[ \t]*$|^[ \t]*>.*$", re.M)
# A Herdr relay (`<hc from=...>` another session's or worker's note) and a pasted block are never Simon's words
# (2026-12-03: a worker's "Merge order: merge #1634" report logged an order he never gave).
# The closing tag may carry attributes too (2026-12-10: pastes closed with `</pasted_content id="...">`, so pasted
# text counted as Simon's own words).
RELAYED_RE = re.compile(r"<(hc|pasted_content)\b[^>]*>[\s\S]*?</\1\b[^>]*>", re.I)
# A relay pasted without its closing tag (a cut-off paste of a worker's result, an HTML-escaped copy) runs from its
# opener to the end of the turn (2026-12-11 04:14 UTC: a truncated <hc from=...> paste re-entered draft mode after
# Simon's exit and held four ordered merges).
UNCLOSED_RELAY_RE = re.compile(r"(?:<|&lt;)(?:hc|pasted_content)\b[^>&]*(?:>|&gt;)[\s\S]*\Z", re.I)
# A turn that opens with another session's attribution is that session's note relayed, not Simon's words.
PEER_OPENER_RE = re.compile(r"\A\W*(?:from (?!this\b|that\b|my\b|our\b|the current\b)(?:the )?[\w .'/-]{1,60}? session\b"
                            r"|another claude session sent a message"
                            r"|this came from another claude session|\[?(?:peer|agent) message\b)", re.I)
# A worker's report delivered as a prompt (hc send arrives as typed text when the relay wrapper is gone): its
# upper-case report opener or a `[from <address>]` tag marks another agent's words, never Simon's. Case-sensitive,
# so Simon's own lower-case "done" stays his exit word (2026-12-11: worker evidence reports entered draft mode).
WORKER_REPORT_RE = re.compile(r"\A\W*(?:REPORT TO ORCHESTRATOR\b|(?:READY|BLOCKED|DONE|EVIDENCE|STATUS|REPORT)(?=[ :#(\-])"
                              r"|\[from [\w.:/-]+\])")
# The hand-back's PR status block (references/tldr-report-formats.md § PR status block): each group label opens a
# group that runs to the next label or a blank line; the PRs under `Needs your ok` await Simon's merge word.
STATUS_HEAD_RE = re.compile(r"^[ \t>#*_-]*(merged|approved, merging|needs your ok|in progress|deferred / blocked"
                            r"|pr status|your call|questions)\b[*_ \t]*(?::|$)", re.I | re.M)
# The hand-back's mandated ask lines (rules/communication.md § Answer first): line 1 `Action needed…`, and the numbered
# steps under the closing `Your call` / `Questions` block.
ACTION_LINE_RE = re.compile(r"^[\s>*_`-]*action needed\b[^\n]*", re.I | re.M)
END_BLOCK_RE = re.compile(r"^[\s>*_`#-]*(?:your call|questions)\b[^\n]*$", re.I | re.M)
ASK_STEP_RE = re.compile(r"^[ \t>*_`-]*\d+[.)][ \t]+[^\n]*", re.M)


def needs_your_ok(text: str) -> set:
    """Every #N under the PR status block's `Needs your ok` group(s)."""
    heads = list(STATUS_HEAD_RE.finditer(text))
    found = set()
    for k, head in enumerate(heads):
        if head.group(1).lower() != "needs your ok":
            continue
        group = text[head.start():heads[k + 1].start() if k + 1 < len(heads) else len(text)]
        found |= set(re.findall(r"#(\d+)\b", re.split(r"\n[ \t]*\n", group, maxsplit=1)[0]))
    return found


# A merge word the assistant quotes for Simon to give ("`merge #1539` ... still pending"): wherever it stands.
ASK_WORD_RE = re.compile(r"\bmerge\s+#(\d+)\b", re.I)


class AskList(set):
    """The PRs a hand-back asked a merge word for. `fresh` is False once a later hand-back asked nothing new:
    the referent carries forward ("merge both" after a status line), a bare "yes" no longer does."""
    fresh = True


def handback_merge_list(text: str) -> set:
    """The PRs a hand-back asks Simon to give a merge word for: its PR status block's `Needs your ok` group, else
    every #N on an `Action needed` line or an end-block numbered step that carries a merge verb. It only names the
    referent of his own reply ("merge both"); his typed words still have to give the order."""
    found = needs_your_ok(text)
    if found:
        return found
    ends = list(END_BLOCK_RE.finditer(text))
    asks = ACTION_LINE_RE.findall(text) + (ASK_STEP_RE.findall(text, ends[-1].end()) if ends else [])
    found = {n for line in asks if MERGE_VERB_RE.search(line) for n in re.findall(r"#(\d+)\b", line)}
    return found | set(ASK_WORD_RE.findall(text or ""))


# Skills whose typed invocation IS Simon's merge word for the PRs its arguments name (the skill itself decides
# MERGE, CLOSE or FLAG after verifying). Only a prompt that OPENS with the slash command counts: the skill tool
# Claude calls writes an isMeta entry, which typed_messages never reads, and a tag pasted mid-message is not his.
MERGE_WORD_SKILLS = ("sk:ship-finish-line-merge-or-close",)
TYPED_SKILL_RE = re.compile(r"\A\s*<command-message>[^<]*</command-message>\s*<command-name>/?([\w:.-]+)</command-name>"
                            r"\s*(?:<command-args>([\s\S]*?)</command-args>)?", re.I)


def skill_merge_order(text: str) -> str:
    """'merge #N #M' for a typed merge-word skill invocation whose arguments name PRs, else ""."""
    m = TYPED_SKILL_RE.match(text or "")
    if not m or m.group(1).lower() not in MERGE_WORD_SKILLS:
        return ""
    args = m.group(2) or ""
    if HOLD_MERGE_RE.search(args) or re.search(r"\bnot\b", args, re.I):
        return ""  # a hold or exclusion inside the arguments: the plain words and the judge decide
    bare = [t.lstrip("#") for t in re.split(r"[\s,]+", args) if re.fullmatch(r"#?\d+", t)]  # "1533 1546"
    numbers = list(dict.fromkeys(PR_REF_RE.findall(args) + bare))
    return f"merge {' '.join('#' + n for n in numbers)} (typed /{m.group(1)})" if numbers else ""


# The arguments of a slash command Simon typed are his words ("/sk:ship-full-detailed-workflow merge when ready <url>",
# 2026-12-10): unwrapped, never dropped with the command's tags. A skill Claude calls writes an isMeta entry, which
# typed_messages never reads.
COMMAND_ARGS_RE = re.compile(r"<command-args>([\s\S]*?)</command-args>", re.I)


def own_text(text: str) -> str:
    """Simon's own words in a typed turn: system blocks and pasted material removed, a typed slash command's
    arguments kept; "" for a relayed note."""
    order = skill_merge_order(text or "")
    text = COMMAND_ARGS_RE.sub(lambda m: "\n" + m.group(1) + "\n", text or "")
    text = PASTED_RE.sub("", UNCLOSED_RELAY_RE.sub("", RELAYED_RE.sub("", SYSTEM_BLOCK_RE.sub("", text)))).strip()
    if order:
        return f"{order}. {text}".strip()
    return "" if PEER_OPENER_RE.match(text) or WORKER_REPORT_RE.match(text) else text


ECHO_MIN_CHARS = 20  # a shorter line ("merge #1830") is his own even when a reply once said the same words


def _flat(text: str) -> str:
    return " ".join(str(text or "").translate(APOSTROPHES).replace("*", "").replace("`", "").lower().split())


def strip_echoes(text: str, said: list, corpus: list = None) -> str:
    """Simon's typed text with every line removed that repeats an earlier assistant message (a reply he pasted back
    to ask about it): a line of at least ECHO_MIN_CHARS characters, quote and bullet marks aside, found inside any
    assistant text of the session. `corpus` is `said` already flattened: typed_messages builds it once per
    assistant message, since re-flattening the whole session per typed message took 20 s on a 947 MB transcript
    and timed the guard out (2026-12-10). Only his own new words can order a merge (2026-12-08: a pasted reply, "#1830,
    #1834, #1833, #1728 and #1655 pass their final check with your waiver", logged five merge orders)."""
    if corpus is None:
        corpus = said if isinstance(said, str) else [_flat(s) for s in said or [] if s]
    if not text or not corpus:
        return text
    # said: a list of assistant texts, or said_corpus()'s flattened lines. A core holds no newline, so a match in
    # the joined corpus is a match inside one text.
    corpus = corpus if isinstance(corpus, str) else "\n".join(corpus)
    keep = []
    alone = len([x for x in text.split("\n") if x.strip()]) == 1
    for line in text.split("\n"):
        core = _flat(re.sub(r"^\s*(?:>+\s*|[-*•]\s+|\d+[.)]\s+)*", "", line))
        if len(core) >= ECHO_MIN_CHARS and core in corpus and not asked_order(line, core, corpus, alone):
            continue
        keep.append(line)
    return "\n".join(keep).strip()


ORDER_LINE_MAX_WORDS = 10
ASKED_TO_TYPE_RE = r'(?:\b(?:say|type|reply|send|write|answer)\W{0,3}|")'


def asked_order(line: str, core: str, corpus: str, alone: bool = True) -> bool:
    """True when a typed line that repeats assistant text is still Simon's own order: it is an explicit merge order
    (explicit_order) and either the whole message and short (at most ORDER_LINE_MAX_WORDS words) or quoted by the
    assistant as words for him to type ('say "merge #2116 when ready"'). A short order line inside a pasted
    multi-line reply stays an echo. 2026-12-10: the hand-back said `Action needed: say "merge #2116
    when ready"`, he typed exactly that, and strip_echoes dropped it as a pasted reply, so neither the decision
    ledger nor this guard saw the order. A pasted status sentence ("#1830, #1834 ... then merge once their checks
    pass.") is longer and unquoted, so it stays an echo."""
    flat = line.translate(APOSTROPHES)
    if not any(explicit_order(flat, (a or b).lstrip("0")) for a, b in PR_NUMBERS_RE.findall(flat)):
        return False
    return ((alone and len(core.split()) <= ORDER_LINE_MAX_WORDS)
            or bool(re.search(ASKED_TO_TYPE_RE + re.escape(core), corpus)))


def typed_origin(entry: dict) -> bool:
    """True when a user entry is a prompt Simon typed: no origin (older Claude Code) or origin kind "human"
    (Claude Code 2.1.33x tags every typed prompt so). A task notification, a peer delivery or any other
    origin is not his."""
    origin = entry.get("origin")
    return not origin or (isinstance(origin, dict) and origin.get("kind") == "human")


class Typed(list):
    """typed_messages' list of (text, merge list, hand-backs); `times[i]` is message i's transcript timestamp
    (ISO, UTC) or "", which dates an order against the PR's commits (order_at_head)."""

    def __init__(self):
        super().__init__()
        self.times = []


def _transcript_index():
    """bin/transcript_index.py (the incremental transcript reader), loaded once."""
    mod = sys.modules.get("_transcript_index")
    if mod is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_transcript_index", Path(__file__).resolve().parent.parent / "bin" / "transcript_index.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules["_transcript_index"] = mod
    return mod


def _typed_init() -> dict:
    return {"merge": [], "fresh": True, "handbacks": 0, "replied": True}


def _typed_step(state: dict, e: dict, streams) -> dict:
    """One transcript entry folded into the typed-message state (typed_messages). Streams: "said" holds every
    main-chain assistant text, flattened (_flat), one per line; "typed" one JSON row per message Simon typed."""
    kind, message = e.get("type"), e.get("message") or {}
    if kind == "assistant" and not e.get("isSidechain"):
        flat = _flat(part_text(message.get("content")))
        if flat:
            streams.append("said", flat + "\n")
    if kind == "assistant" and message.get("stop_reason") == "end_turn":
        state["handbacks"] += 1
        found = handback_merge_list(part_text(message.get("content")))
        if found:
            # Asks since Simon's last typed message add up ("merge #1539" then "merge #1339", then "merge both");
            # an ask made before his last message is not carried into a new one (it was answered or dropped).
            state["merge"] = sorted(found if state["replied"] else set(state["merge"]) | found)
            state["fresh"], state["replied"] = True, False
        elif state["merge"]:
            # A hand-back with no merge ask (a status line) keeps the last ask as the referent of "merge both",
            # the fix for "merge both" refused after a one-line status reply (2026-12-02).
            state["fresh"] = False
        return state
    text = None
    if kind == "attachment":
        att = e.get("attachment") or {}
        origin = att.get("origin") if isinstance(att.get("origin"), dict) else {}
        if (att.get("type") == "queued_command" and not att.get("isMeta") and att.get("commandMode") != "task-notification"
                and origin.get("kind") not in ("task-notification", "peer")):
            text = _content_text(att.get("prompt") or "")
    elif (kind == "user" and not e.get("isMeta") and not e.get("isSidechain") and not e.get("isCompactSummary")
          and typed_origin(e)):
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list) and not any(isinstance(x, dict) and x.get("type") == "tool_result"
                                                   for x in content):
            text = part_text(content)
    text = strip_echoes(own_text(text), streams.read("said")) if text else ""
    if text:
        streams.append("typed", json.dumps([text, state["merge"], state["fresh"], state["handbacks"],
                                            str(e.get("timestamp") or "")]) + "\n")
        state["replied"] = True
    return state


def _typed_version() -> str:
    """The typed fold's version: this file's hash, so any change to what counts as typed rebuilds the index."""
    try:
        return hashlib.sha1(Path(__file__).read_bytes()).hexdigest()[:16]
    except OSError:
        return "unknown"


_TYPED_CACHE: dict = {}


def _typed_fold(path: str):
    """(state, streams) of the typed fold: the incremental index (bin/transcript_index.py), parsing only what was
    appended since the last read; the whole transcript in memory only when the index cannot be used."""
    try:
        st = os.stat(path)
        memo = (path, st.st_ino, st.st_size, st.st_mtime_ns)  # the same file, unchanged since the last read
    except OSError:
        memo = None
    if memo and memo in _TYPED_CACHE:
        return _TYPED_CACHE[memo]
    ti = _transcript_index()
    try:
        got = ti.fold(path, "typed", _typed_version(), _typed_init, _typed_step, streams=("said", "typed"))
    except Exception:
        got = ti.fold_memory(path, _typed_init, _typed_step)
    if memo:
        _TYPED_CACHE[memo] = got
    return got


def said_corpus(path: str) -> str:
    """Every main-chain assistant text of the session, flattened, one per line: strip_echoes' corpus."""
    if not path:
        return ""
    return _typed_fold(path)[1].read("said")


def typed_messages(path: str) -> tuple:
    """([(text, merge list it answers, hand-backs before it)], hand-backs in all) for every message Simon
    typed, oldest first:
    turn-opening prompts and prompts queued mid-turn. Tool results (an AskUserQuestion answer included),
    isMeta entries, harness prompts (a task notification, a peer delivery) and sidechains are not his.
    Read from the session's transcript index (_typed_fold), so a 136 MB transcript costs only its new bytes."""
    msgs = Typed()
    if not path:
        return msgs, 0
    state, streams = _typed_fold(path)
    for line in streams.lines("typed"):
        try:
            text, merge, fresh, handbacks, stamp = json.loads(line)
        except ValueError:
            continue
        asked = AskList(merge)
        asked.fresh = fresh
        msgs.append((text, asked, handbacks))
        msgs.times.append(stamp)
    return msgs, state["handbacks"]


# ---------------------------------------------------------------- the default-branch push

def _push_default(repo: str, args: list) -> str:
    """The default branch this `git push` writes ("" for none): main/master or the remote's HEAD branch,
    pushed by name, through HEAD or a bare push, deleted, or as part of --all/--mirror."""
    texts = [a.text for a in args if not a.dyn]
    opts, pos, k = [], [], 0
    while k < len(texts):
        t = texts[k]
        if t in ("-o", "--push-option", "--repo", "--receive-pack", "--exec"):
            k += 2
            continue
        (opts if t.startswith("-") else pos).append(t)
        k += 1
    remote = pos[0] if pos else "origin"
    defaults = set(DEFAULT_BRANCHES)
    head = _git(repo, "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD")
    if "/" in head:
        defaults.add(head.split("/", 1)[1])
    if {"--all", "--mirror"} & set(opts):
        return "every branch"
    strip = lambda ref: re.sub(r"^refs/heads/", "", ref.lstrip("+"))
    if {"-d", "--delete"} & set(opts):
        return next((strip(r) for r in pos[1:] if strip(r) in defaults), "")
    if len(pos) <= 1 and len(texts) == len(args):
        dest = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{push}")
        branch = dest.split("/", 1)[1] if "/" in dest else current_branch(repo)
        return branch if branch in defaults else ""
    for spec in pos[1:]:
        src, _, dst = spec.lstrip("+").partition(":")
        dst = strip(dst or src)
        dst = current_branch(repo) if dst == "HEAD" else dst
        if dst in defaults:
            return dst
    return ""


UNKNOWN_DIR_PUSH_DENY = ("Blocked: this push runs after a cd the guard cannot follow (a shell variable or `cd -`), so "
                         "the branch it pushes is unknown. cd to a literal path, use `git -C <literal path> push`, or "
                         "name the branch: `git push origin <branch>`.")


def unknown_dir_push(args: list, payload: dict, allow_main: bool) -> str:
    """A push whose directory the scan lost: "" when the command alone names destinations that are no default
    branch (or a default one Simon ordered); otherwise why it is denied. The session's own folder says nothing about the folder the push runs
    in, in either direction (a feature-branch session can reach a main checkout through a variable)."""
    if any(a.dyn for a in args):
        return UNKNOWN_DIR_PUSH_DENY
    texts = [a.text for a in args]
    opts, pos, k = [], [], 0
    while k < len(texts):
        t = texts[k]
        if t in ("-o", "--push-option", "--repo", "--receive-pack", "--exec"):
            k += 2
            continue
        (opts if t.startswith("-") else pos).append(t)
        k += 1
    if {"--all", "--mirror"} & set(opts) or len(pos) <= 1:
        return UNKNOWN_DIR_PUSH_DENY
    strip = lambda ref: re.sub(r"^refs/heads/", "", ref.lstrip("+"))
    for spec in pos[1:]:
        src, _, dst = spec.lstrip("+").partition(":")
        dst = strip(dst or src)
        if dst == "HEAD" or (not dst and src == "HEAD"):
            return UNKNOWN_DIR_PUSH_DENY
        if dst in DEFAULT_BRANCHES:
            return main_push_denial(dst, payload, allow_main)
    return ""


PUSH_WORD_RE = re.compile(r"\bpush(?:ed|es|ing)?\b", re.I)
NEGATORS = {"don't", "dont", "do", "not", "never", "no", "without", "stop", "hold", "cancel", "won't", "shouldn't",
            "cannot", "can't", "wait"}


def _negated_before(text: str, at: int) -> bool:
    """A negator among the last three words before `at`, inside the same clause (a comma, colon or a
    then/and/so/ok/ie/but join ends a clause, so "no regressions then merge" is no negation)."""
    clause = re.split(r"[.,;:!?\n()]|\b(?:then|and|so|ok|okay|ie|yes|but)\b", text[:at].casefold())[-1]
    return any(w.strip("'\"*_") in NEGATORS for w in clause.split()[-3:])


def push_denial(repo: str, args: list, payload: dict, allow_main: bool) -> str:
    target = _push_default(repo, args)
    return main_push_denial(target, payload, allow_main) if target else ""


def main_push_denial(target: str, payload: dict, allow_main: bool) -> str:
    """Why a push that writes the default branch `target` may not run; "" when Simon ordered it."""
    if not allow_main:
        return (f"Blocked: push to the default branch ({target}). Branch first (git switch -c <branch>) and "
                "push there. A push to the default branch needs AGENT_ALLOW_MAIN_COMMIT in the environment "
                "the session started with plus the user's own \"push\"; a prefix typed into the command does "
                "not count.")
    msgs, handbacks = typed_messages(str(payload.get("transcript_path") or ""))
    turn = [t for t, _, h in msgs if h == handbacks]
    ordered = any(PUSH_WORD_RE.search(t) and not _negated_before(t, PUSH_WORD_RE.search(t).start()) for t in turn)
    if any(PUSH_WORD_RE.search(t) for t in turn):  # prefilter: only a turn naming a push is judged
        verdict = _haiku("push-order", {"messages": [t[:1500] for t in turn[-6:]]})
        if verdict.get("ok") is not None:
            ordered = verdict["ok"]
    if not ordered:
        return ("Blocked: a push to the default branch runs only when the user's own words this turn say "
                "\"push\". A yes to an option you wrote is not that. Ask, and stop.")
    return ""


# ---------------------------------------------------------------- the monitoring-only path

def _check_time(c: dict) -> str:
    """completedAt, else startedAt, as an ISO string; "" when neither is set (gh reports an unset
    time as 0001-01-01)."""
    for field in ("completedAt", "startedAt"):
        t = str(c.get(field) or "")
        if t and not t.startswith("0001-"):
            return t
    return ""


def latest_checks(rollup: list) -> list:
    """The newest entry per check identity (a CheckRun's workflowName + name, a StatusContext's
    context), by completedAt, else startedAt, else list order. Branch protection reads only the
    latest run per check, so a superseded run never decides readiness. A pending entry always ranks
    newest: an unfinished run has not been superseded, and a queued rerun may carry no time yet."""
    latest: dict = {}
    for i, c in enumerate(c for c in rollup if isinstance(c, dict)):
        if "state" in c and "status" not in c:
            key = ("status", c.get("context") or c.get("name") or "")
            pending = c.get("state") in ("PENDING", "EXPECTED")
        else:
            key = ("run", c.get("workflowName") or "", c.get("name") or "")
            pending = c.get("status") != "COMPLETED"
        rank = (pending, _check_time(c), i)
        if key not in latest or rank >= latest[key][0]:
            latest[key] = (rank, c)
    return [c for _, c in latest.values()]


PASSED_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}

# A MONITORING-ONLY merge: Simon gave standing authorization (references/git-pr-deploy.md §
# Monitoring-only changes) for a PR whose every file sits inside the paths his local overlay declares
# for the project's monitoring bot (bin/monitoring_only.py owns the class). With no merge words it runs
# only when ALL hold, each read fresh, and any read error declines:
#   - the command is ONE plain `gh pr merge <N> -R github.com/<owner/name> --match-head-commit <40-hex sha>`
#     with at most one --squash (or -s) flag: no env assignment, wrapper, pipe, compound,
#     substitution, GH_REPO/GH_HOST in the environment, --auto or --admin, so what is checked is what
#     merges, and GitHub refuses the merge if the head moved after the check;
#   - the overlay entry lists that exact owner/name and declares the paths;
#   - one gh pr view of that repo shows the PR open, isDraft false, MERGEABLE, merge state CLEAN or
#     HAS_HOOKS, review decision none or APPROVED, based on the default branch, every check passing as
#     monitoring_not_ready reads it (each overlay requiredChecks entry SUCCESS on every run on the head), a
#     squash merge (no queue, or a queue that squashes), a complete file list with
#     known change types (no rename or copy) and every path inside the paths, and a head equal to the
#     pinned sha; and the base renamed, copied or removed none of the PR's paths since it branched;
#   - this session's newest gate record for that branch and exact head is a standard or deep PASS
#     whose reason ends with monitoring_only.BAR_PHRASE, or the overlay's gateOwners ledger holds a PASS at
#     standard or above on that head (_remote_gate, as on the bot fix path);
#   - no message is read: Simon, 25 Nov, "bot fixes are always auto merge".
# No --rebase: replaying the PR's commits one by one can undo a base change the PR's net file list never
# shows (a commit that repeats a base change, then one that reverts it). Squash or a merge commit applies
# the net diff the file list describes.
# Squash only: a merge commit would make every ancestor PR's head part of the default branch, which GitHub
# then marks merged too (a product PR the bot branched from, its change reverted in the bot PR). No -d: it
# switches and pulls the local checkout.
MONITORING_FLAGS = {"--squash", "-s"}

# One budget for the whole hook run, under the timeout settings.json gives this hook: a hook that runs
# past its timeout is a non-blocking error, so the merge would go ahead. Every subprocess on this path
# gets only the time left, and the path declines once too little remains.
HOOK_STARTED = time.monotonic()

# 80 s, 10 s under the 90 s hook timeout (the scans after the last read and the deny fit). It was 22 s under 30 s
# until 2026-12-10, when the Mac at load 27 on 8 cores ran every read ~4x slower and the guard declined two valid
# bot-PR merges (#2089, #2042) with "did not decide within its time limit". Each read keeps its own cap (min(8,
# time_left())), so a stalled read still ends; only a loaded machine gets the room to finish.
MONITORING_BUDGET_S = 80.0

class OutOfTime(Exception):
    pass


def time_left(need: float = 0.5) -> float:
    left = MONITORING_BUDGET_S - (time.monotonic() - HOOK_STARTED)
    if left < need:
        raise OutOfTime()
    return left


# Read from the hook's own environment, which the harness shares with the Bash tool's; a host set only
# in a shell profile could still differ, which the full --match-head-commit pin makes fail at GitHub.
MONITORING_ENV = ("GH_REPO", "GH_HOST", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")

MONITORING_FIELDS = ("number,headRefName,headRefOid,baseRefName,state,url,isDraft,mergeable,"
                     "mergeStateStatus,reviewDecision,statusCheckRollup,files,changedFiles,author,isCrossRepository,labels")

GATE_LINE_RE = re.compile(r"\Agate: ([^\s]+) ([0-9a-f]+) (PASS|BLOCKED|N/A)(?: (hotfix|light|standard|deep)(?= |$))?([^\n]*)\Z")

FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")

def _ledger_read(payload: dict, *args: str) -> tuple:
    """(ok, stdout) from this hook's sibling intent-ledger.sh; ok False on any failure, so the
    monitoring path can tell a failed read from an empty one."""
    script = os.path.join(os.path.dirname(os.path.realpath(__file__)), "intent-ledger.sh")
    if not os.path.isfile(script):
        return False, ""
    try:
        p = _run(["bash", script, *args], text=True, capture_output=True, timeout=min(5, time_left()),
                           input=json.dumps({"session_id": payload.get("session_id", ""),
                                             "cwd": payload.get("cwd", "")}))
    except OutOfTime:
        raise
    except Exception:
        return False, ""
    return p.returncode == 0, p.stdout or ""


def _monitoring_module():
    bin_dir = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "bin")
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    try:
        import monitoring_only
    except Exception as exc:  # a named cause, not a bare traceback: every caller still declines
        raise RuntimeError(f"bin/monitoring_only.py could not be loaded ({type(exc).__name__}: {exc})") from exc
    return monitoring_only


# `gh pr merge` options that take a value, so the value is never read as the PR selector.
GH_MERGE_OPTS_WITH_VALUE = {"-R", "--repo", "-t", "--subject", "-b", "--body", "-F", "--body-file",
                            "-A", "--author-email", "--match-head-commit"}

# The whole selector must be a PR number or a GitHub PR URL: a branch named "feature/pull/12" is no #12.
SELECTOR_RE = re.compile(r"#?(\d+)|(?:https?://)?(?:www\.)?github\.com/[^/\s]+/[^/\s]+/pull/(\d+)/?")

def selector_number(selector: str) -> str:
    m = SELECTOR_RE.fullmatch(selector)
    return (m.group(1) or m.group(2)) if m else ""


def merge_target(words: list) -> tuple:
    """(selector, number, repo) a `gh pr merge` names: a bare number, `#N` or a /pull/N URL, and the
    -R/--repo value. A branch name or no argument gives no number, which the guard denies because
    the user's words cannot be matched to it."""
    selector, repo, rest = "", "", list(words[3:])
    while rest:
        w = rest.pop(0)
        if w in GH_MERGE_OPTS_WITH_VALUE:
            value = rest.pop(0) if rest else ""
            repo = value if w in ("-R", "--repo") else repo
        elif w.startswith("--repo="):
            repo = w.split("=", 1)[1]
        elif w.startswith("-R") and len(w) > 2:  # an attached value: -Rowner/name
            repo = w[2:]
        elif not w.startswith("-") and not selector:
            selector = w
    return selector, selector_number(selector), repo


NON_LITERAL_RE = re.compile(r"[$`]|^(?:''|\"\")$")

def finite_merge_messages(path):
    """Project only merge permissions; preserve transcript positions, timestamps and independent holds."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
    import decision_ledger
    messages, _ = typed_messages(path)
    window = Typed()
    window.times = getattr(messages, "times", [])
    for text, asked, handbacks in messages:
        finite = decision_ledger.finite_merge_text(text)
        window.append((finite, asked if finite else set(), handbacks))
    return window


def monitoring_shape(command: str) -> tuple:
    """(number, slug, pinned sha, why_not) for the one command shape the path accepts."""
    if not re.fullmatch(r"[ -~]+", command) or any(ch in command for ch in ";&|<>()$`\\'\"") \
            or any(os.environ.get(k) for k in MONITORING_ENV):
        return "", "", "", "the command must be one plain `gh pr merge`, with no shell syntax or GH_REPO/GH_HOST"
    words = command.split()
    if words[:3] != ["gh", "pr", "merge"]:
        return "", "", "", "the command must start with `gh pr merge`, with no env assignment or wrapper"
    number = slug = pinned = ""
    flags = set()
    rest = words[3:]
    while rest:
        w = rest.pop(0)
        if w in ("-R", "--repo", "--match-head-commit") and rest:
            value = rest.pop(0)
            if w == "--match-head-commit":
                pinned = value if not pinned else "conflict"
            else:
                slug = value if not slug else "conflict"
        elif w.startswith("--repo="):
            slug = w.split("=", 1)[1] if not slug else "conflict"
        elif w.startswith("--match-head-commit="):
            pinned = w.split("=", 1)[1] if not pinned else "conflict"
        elif w in MONITORING_FLAGS:
            if "method" in flags:
                return "", "", "", f"`{w}` repeats a method flag"
            flags.add("method")
        elif re.fullmatch(r"\d+", w) and not number:
            number = w
        else:
            return "", "", "", f"`{w}` is outside the monitoring-only merge shape"
    if not number:
        return "", "", "", "the command names no bare PR number"
    # `-R owner/name` and `-R github.com/owner/name` name the same repository (2026-12-10: the bare form cost a
    # round trip). GH_HOST in the hook's environment is refused above, and the pinned full head sha fails at any
    # other host, so the bare form pins nothing less.
    host_slug = re.fullmatch(r"(?:https?://)?(?:github\.com/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?", slug)
    if not host_slug:
        return "", "", "", ("the command needs `-R <owner>/<name>` (or `-R github.com/<owner>/<name>`) naming the "
                            "repository once")
    slug = host_slug.group(1)
    if not FULL_SHA_RE.fullmatch(pinned.lower()):
        return "", "", "", "the command needs `--match-head-commit <full 40-character head sha>` once"
    return number, slug, pinned.lower(), ""


def _gh_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in MONITORING_ENV}
    return {**env, "GH_HOST": "github.com"}


def monitoring_default_branch(slug: str) -> str:
    try:
        p = _run(["gh", "repo", "view", slug, "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"],
                           capture_output=True, text=True, timeout=min(8, time_left()), env=_gh_env())
    except OutOfTime:
        raise
    except Exception:
        return ""
    name = p.stdout.strip() if p.returncode == 0 else ""
    return name if re.fullmatch(r"[\w./-]+", name) else ""


def _local_base_moves(where, head: str, base: str):
    """The base branch's renames, copies and removals since `head` branched, as compare-API file rows, read from the
    local checkout `where` after fetching both commits; None when they cannot be read. GitHub's compare lists at
    most 300 files, so a busy base needs this (2026-12-10: an SRE PR waited hours on "300 or more files")."""
    if not where:
        return None

    def git(*args, cap=3):
        return _run(["git", "-C", where, *args], capture_output=True, text=True, timeout=min(cap, time_left()))
    try:
        if git("cat-file", "-e", f"{head}^{{commit}}").returncode != 0:
            git("fetch", "--quiet", "--no-tags", "origin", head, cap=8)
        if git("fetch", "--quiet", "--no-tags", "origin", f"refs/heads/{base}", cap=8).returncode != 0:
            return None
        base_sha = git("rev-parse", "--verify", "-q", "FETCH_HEAD^{commit}").stdout.strip()
        fork = git("merge-base", head, base_sha).stdout.strip() if FULL_SHA_RE.fullmatch(base_sha) else ""
        if not FULL_SHA_RE.fullmatch(fork):
            return None
        d = git("diff", "--name-status", "-M", "-C", "--diff-filter=RCD", fork, base_sha, cap=5)
    except OutOfTime:
        raise
    except Exception:
        return None
    if d.returncode != 0:
        return None
    rows = []
    for line in d.stdout.splitlines():
        parts = line.split("\t")
        code = parts[0][:1]
        if code in ("R", "C") and len(parts) == 3:
            rows.append({"status": "renamed" if code == "R" else "copied", "previous_filename": parts[1],
                         "filename": parts[2]})
        elif code == "D" and len(parts) == 2:
            rows.append({"status": "removed", "filename": parts[1]})
        else:
            return None
    return rows


def monitoring_base_moves(slug: str, head: str, base: str, paths: set, where=None) -> str:
    """Why the base branch's own changes since the PR branched could carry the PR's edit outside the
    bot paths; "" when they cannot. Git applies an edit to a file the base renamed at its new path, so a
    PR whose file list is all bot paths could still change a product file: any base-side rename, copy
    or removal of a path the PR touches declines, as does a compare that cannot be read whole."""
    try:
        # The branch name is URL-encoded: a "#" or "?" in it would otherwise cut the path short.
        p = _run(["gh", "api", f"repos/{slug}/compare/{head}...{quote(base, safe='')}"], capture_output=True,
                           text=True, timeout=min(8, time_left()), env=_gh_env())
        data = json.loads(p.stdout) if p.returncode == 0 else None
    except OutOfTime:
        raise
    except Exception:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        return "the base branch's changes since the PR branched could not be read"
    files = data["files"]
    if len(files) >= 300:
        files = _local_base_moves(where, head, base)
        if files is None:
            return ("the base branch changed 300 or more files since the PR branched and the local checkout could "
                    "not list its renames: merge the base in and rerun the bar")
    for f in files:
        status = f.get("status") if isinstance(f, dict) else None
        if (status not in ("added", "modified", "removed", "renamed", "copied", "changed", "unchanged")
                or not isinstance(f.get("filename"), str)
                or (status in ("renamed", "copied") and not isinstance(f.get("previous_filename"), str))):
            return "the base branch's changes since the PR branched could not be read"
        before = f.get("previous_filename") or f.get("filename")
        parts = before.split("/")[:-1]
        folders = ["/".join(parts[:k]) + "/" for k in range(1, len(parts) + 1)]
        # A rename moves the PR's edit to the file, and git's directory-rename detection can move a file the
        # PR adds anywhere under a renamed folder, so a PR path under any folder of the old path declines too.
        if status in ("renamed", "copied", "removed") and (
                {before, f.get("filename")} & paths or any(x.startswith(d) for d in folders for x in paths)):
            return (f"the base branch {status} {before} since the PR branched, so the PR's edit to it or "
                    "beside it could land elsewhere: merge the base in and rerun the bar")
    return ""


def monitoring_merge_method(slug: str, base: str, command: str) -> str:
    """Why the merge would not squash; "" when it does. A merge queue on the base uses its own method,
    which must be SQUASH; with no queue the command must name --squash. A rebase replays commits and a
    merge commit marks ancestor PRs merged, so both decline. An unreadable rule set declines."""
    try:
        p = _run(["gh", "api", f"repos/{slug}/rules/branches/{quote(base, safe='')}"], capture_output=True, text=True,
                           timeout=min(8, time_left()), env=_gh_env())
        rules = json.loads(p.stdout) if p.returncode == 0 else None
    except OutOfTime:
        raise
    except Exception:
        rules = None
    if not isinstance(rules, list) or not all(isinstance(r, dict) and isinstance(r.get("type"), str) and r["type"]
                                              for r in rules):
        return f"the rules on {base} could not be read, so the merge method is unknown"
    # A queue set up in classic branch protection is absent from the rule set: GraphQL's mergeQueue
    # covers both kinds, and an unreadable answer declines.
    owner, _, name = slug.partition("/")
    query = ("query($o:String!,$n:String!,$b:String!){repository(owner:$o,name:$n)"
             "{mergeQueue(branch:$b){configuration{mergeMethod}}}}")
    try:
        g = _run(["gh", "api", "graphql", "-f", f"query={query}", "-F", f"o={owner}", "-F", f"n={name}",
                            "-F", f"b={base}"], capture_output=True, text=True, timeout=min(8, time_left()),
                           env=_gh_env())
        repo_data = ((json.loads(g.stdout) if g.returncode == 0 else {}).get("data") or {}).get("repository")
    except OutOfTime:
        raise
    except Exception:
        repo_data = None
    if not isinstance(repo_data, dict) or "mergeQueue" not in repo_data:
        return f"the merge queue on {base} could not be read, so the merge method is unknown"
    graph_queue = repo_data.get("mergeQueue")
    if graph_queue is not None:
        method = str(((graph_queue or {}).get("configuration") or {}).get("mergeMethod") or "").upper()
        if method != "SQUASH":
            return f"the merge queue on {base} uses {method or 'an unknown method'}"
    queues = [r for r in rules if r.get("type") == "merge_queue"]
    if graph_queue is not None and not queues:
        return ""
    if queues:
        methods = {str((r.get("parameters") or {}).get("merge_method") or "").upper() for r in queues}
        return "" if methods == {"SQUASH"} else f"the merge queue on {base} uses {', '.join(sorted(methods))}"
    words = command.split()
    return "" if MONITORING_FLAGS & set(words) else "with no merge queue the command must name --squash"


CHECKS_DENIED = "this host's GitHub token cannot read check runs (a fine-grained token needs Checks: read)"


def monitoring_pr(number: str, slug: str) -> dict:
    """The PR as MONITORING_FIELDS reads it, or {} when unreadable. A fine-grained token without Checks
    permission fails the whole `gh pr view` once statusCheckRollup is asked for (gh prints nothing), so
    the PR is read again without it and carries why its checks are missing: the check list then declines
    under that named cause instead of every cause reading as a failed lookup."""
    def read(fields: str):
        p = _run(["gh", "pr", "view", number, "--repo", slug, "--json", fields],
                 capture_output=True, text=True, timeout=min(8, time_left()), env=_gh_env())
        data = json.loads(p.stdout) if p.returncode == 0 else None
        return (data if isinstance(data, dict) else None), p.stderr or ""
    try:
        pr, err = read(MONITORING_FIELDS)
        if pr is None and "statusCheckRollup" in err and "not accessible" in err:
            pr, _ = read(MONITORING_FIELDS.replace("statusCheckRollup,", ""))
            if pr is not None:
                pr["statusCheckRollup"], pr["checksError"] = None, CHECKS_DENIED
    except OutOfTime:
        raise
    except Exception:
        pr = None
    return pr or {}


CHECK_PAGE = 100  # gh reads at most this many contexts; a full page may be truncated

def monitoring_not_ready(pr: dict, required: list, default_branch: str, collect: list = None) -> str:
    """Stricter than pr_not_ready, and local to this path. isDraft must be false, the base the default
    branch, and the check list complete and well formed. Nothing may be pending, and any failed or
    cancelled check declines, a rerun gone green included, except a cancel superseded_cancels proves a
    later all-green run of the same workflow replaced. Each of the overlay's requiredChecks must
    have succeeded on every run on the head, so a rollup of skips alone never passes. The hook takes the
    first failing check; the --explain dry-run passes `collect` to list every one."""
    found = []
    for why in itertools.chain(_monitoring_state_causes(pr, default_branch), _monitoring_check_causes(pr, required)):
        if collect is None:
            return why
        found.append(why)
    if collect is not None:
        collect.extend(found)
    return found[0] if found else ""


def _monitoring_state_causes(pr: dict, default_branch: str):
    """Each failing PR-state check of monitoring_not_ready, in its order."""
    if pr.get("state") != "OPEN":
        yield f"the PR is {str(pr.get('state', 'unknown')).lower()}"
    if pr.get("isDraft") is not False:
        yield "the PR is a draft" if pr.get("isDraft") else "the PR's draft state could not be read"
    if pr.get("mergeable") != "MERGEABLE":
        yield f"mergeable is {pr.get('mergeable') or 'unknown'}"
    # Only a PR GitHub would merge or enqueue at once: anything short of that (a review still required,
    # the branch behind, a blocked rule) makes `gh pr merge` turn on auto-merge, which merges later with
    # no further check.
    if pr.get("mergeStateStatus") not in ("CLEAN", "HAS_HOOKS"):
        yield f"the merge state is {pr.get('mergeStateStatus') or 'unknown'}, so the merge would not run at once"
    # No decision (null, or "" as gh prints it) or APPROVED; a missing key or any other value is unknown.
    if "reviewDecision" not in pr or pr["reviewDecision"] not in (None, "", "APPROVED"):
        yield f"the review decision is {pr.get('reviewDecision') or 'unreadable'}"
    if not default_branch or pr.get("baseRefName") != default_branch:
        yield (f"the PR targets {pr.get('baseRefName') or 'an unknown branch'}, not the repository's "
                f"default branch {default_branch or '(unreadable)'}")


def _instant(stamp: str):
    """A gh ISO time as a datetime, or None when unreadable. Compared as instants, never as strings
    ("12:00:00Z" sorts before "12:00:00.500Z")."""
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6})\d*)?Z", stamp or "")
    if not m:
        return None
    return datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(
        microsecond=int((m.group(2) or "0").ljust(6, "0")))


RUN_URL_RE = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/actions/runs/(\d+)/job/\d+")


def _run_of(c: dict):
    """(repo, run id) of a GitHub Actions CheckRun, read from its detailsUrl; None when unreadable."""
    m = RUN_URL_RE.fullmatch(str(c.get("detailsUrl") or ""))
    return (m.group(1).lower(), int(m.group(2))) if m else None


def superseded_cancels(rollup: list) -> set:
    """Rollup indices of CANCELLED CheckRuns a later workflow run replaced. A workflow with concurrency
    cancel-in-progress starts two runs on one head and cancels the first; the later run of the SAME
    workflow on the SAME head (the rollup is the head's) is the one that counts. A cancel at index i is
    superseded only when its run id reads from detailsUrl and another run of the same repo and
    workflowName exists with a higher run id (created later), whose every check is COMPLETED SUCCESS or
    SKIPPED, which ran a job of the same name to SUCCESS, and whose earliest startedAt is not before the
    cancelled run's earliest time. A FAILURE is never superseded, nor a cancel beside a success in its
    own run (two jobs can share a name), nor one whose run id or times cannot be read."""
    groups: dict = {}
    for i, c in enumerate(rollup):
        if not isinstance(c, dict) or ("state" in c and "status" not in c):
            continue
        run = _run_of(c)
        if run and c.get("workflowName"):
            groups.setdefault((run[0], c["workflowName"], run[1]), []).append((i, c))

    def start(checks, started_only):
        times = []
        for _, c in checks:
            stamp = str(c.get("startedAt") or "")
            if (not stamp or stamp.startswith("0001-")) and not started_only:
                stamp = _check_time(c)
            when = _instant(stamp) if stamp and not stamp.startswith("0001-") else None
            if when is None:
                return None
            times.append(when)
        return min(times) if times else None

    green = {k: v for k, v in groups.items() if all(
        c.get("status") == "COMPLETED" and c.get("conclusion") in ("SUCCESS", "SKIPPED") for _, c in v)}
    out = set()
    for (repo, workflow, run_id), checks in groups.items():
        cancels = [(i, c) for i, c in checks if c.get("status") == "COMPLETED" and c.get("conclusion") == "CANCELLED"]
        began = start(checks, started_only=False) if cancels else None
        if began is None:
            continue
        for i, c in cancels:
            for (r2, w2, id2), later in green.items():
                if (r2, w2) != (repo, workflow) or id2 <= run_id:
                    continue
                later_start = start(later, started_only=True)
                if later_start is None or later_start < began:
                    continue
                if any(l.get("name") == c.get("name") and l.get("conclusion") == "SUCCESS" for _, l in later):
                    out.add(i)
                    break
    return out


def _monitoring_check_causes(pr: dict, required: list):
    """Each failing check-list condition of monitoring_not_ready, in its order. An unreadable or possibly
    truncated list ends the read; any other failure reads on, so the first yielded is the hook's cause."""
    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list) or not rollup or not all(isinstance(c, dict) for c in rollup):
        yield "the PR's checks could not be read" + (f": {pr['checksError']}" if pr.get("checksError") else "")
        return
    if len(rollup) >= CHECK_PAGE:
        yield f"the PR reports {len(rollup)} checks, so the list may be truncated"
        return
    runs = []
    superseded = superseded_cancels(rollup)
    for i, c in enumerate(rollup):
        if "state" in c and "status" not in c:  # a commit status context
            if not c.get("context"):
                yield "a check on the PR has no name or status"
            elif c.get("state") != "SUCCESS":
                yield f"{c['context']} is {str(c.get('state')).lower()}"
            continue
        if not (c.get("name") and c.get("status")):
            yield "a check on the PR has no name or status"
            continue
        if c.get("status") != "COMPLETED":
            yield f"{c['name']} is still {str(c.get('status')).lower()}"
            continue
        stamp = _check_time(c)
        when = _instant(stamp) if stamp else None
        if stamp and when is None:
            yield f"{c['name']} carries an unreadable time ({stamp[:30]}), so the order of its runs is unknown"
            continue
        if i in superseded:
            continue
        runs.append(((c.get("workflowName") or "", c["name"]), "", when, i, c))
    for key, run, when, i, c in runs:
        # Any failed or cancelled check declines, even beside a later success of the same name: two jobs
        # can share a display name in one run, so a success is no proof the failed job ran again. The one
        # exception is a cancel superseded_cancels proves was replaced by a later, all-green run of the
        # same workflow (dropped above). After any other rerun, the PR waits for Simon's merge word.
        verdict = c.get("conclusion")
        # Stricter than PASSED_CONCLUSIONS on purpose: a NEUTRAL check declines here too.
        if verdict not in ("SUCCESS", "SKIPPED"):
            yield f"{key[1]} concluded {str(verdict).lower()}"
    for name in required:
        workflow, job = name.split(" / ", 1)
        ran = [r for r in runs if r[0] == (workflow, job)]
        if any(not r[2] for r in ran):
            yield f"a run of the bot's own check {name} has no recorded time, so its latest run is unknown"
        # Every run of a required bot check on this head must succeed: which run is newest cannot be read
        # for certain from start and finish times that overlap, so an older success never masks a skip.
        if not ran or any(r[4].get("conclusion") != "SUCCESS" for r in ran):
            yield f"the bot's own check {name} has not succeeded on every run"


def _delegated(payload: dict) -> bool:
    """A delegated worker or an Agent-tool subagent: its transcript holds the task brief, not the user's
    own messages and answers, so it never merges a monitoring-only PR; the parent session does."""
    return (os.environ.get("AGENT_DELEGATED_WORKER") == "1" or bool(payload.get("agent_id"))
            or bool(payload.get("agent_type"))
            or "/subagents/" in str(payload.get("transcript_path") or "").replace(os.sep, "/"))


def monitoring_merge(payload: dict, command: str, words: list, collect: list = None, facts: dict = None, *, standing_sre=None) -> tuple:
    """(allowed, cause, declared): the monitoring-only merge path. `declared` is True when the
    command's repository declares monitoring-only paths (or its overlay could not be read), so the
    deny message adds this path's own Cause line only where it applies. The hook stops at the first
    failing check; the --explain dry-run passes `collect` to read on and list every check that fails,
    stopping only where a later check needs an earlier read. `facts["monitoring_only"]` is set True
    once the PR's file list reads whole and inside the declared paths."""
    facts = facts if facts is not None else {}
    causes = []

    def fail(cause: str) -> bool:
        """Record a failed check; True when the caller must stop here (the hook, not the dry-run)."""
        causes.append(cause)
        return collect is None

    def result() -> tuple:
        if collect is not None:
            collect.extend(causes)
        return (False, causes[0], True) if causes else (True, "", True)

    selector, number, repo = merge_target(words)
    # Case is kept for the overlay lookup: the registry's work/personal boundary match is case-sensitive,
    # so a lowercased owner reads as the other boundary (the fix for a draft that denied every real merge).
    hosted = re.fullmatch(r"(?:https?://)?github\.com/([^/\s]+/[^/\s]+?)(?:\.git)?/?", repo or "")
    named = hosted.group(1) if hosted else (repo or "")  # github_slug lowercases; this keeps the case
    if not number or not named or NON_LITERAL_RE.search(selector):
        return False, "", False
    try:
        mo = _monitoring_module()
        spec, error = mo.spec_for(named)
    except Exception as exc:
        fail(f"bin/monitoring_only.py could not be loaded ({exc})")
        return result()
    if error.startswith("the connector overlay could not be read"):
        fail(f"{error}, so whether this repo declares monitoring-only paths is unknown")
        return result()
    if error:  # this repo's own entry is malformed
        fail(error)
        return result()
    if not spec:
        return False, "", False
    number, slug, pinned, why = monitoring_shape(command.strip())
    if why:
        fail(why)
        return result()
    if slug.lower() != named.lower():
        fail("the command names its repository more than once")
        return result()
    pr = monitoring_pr(number, slug)
    if not pr:
        fail("the PR lookup failed")
        return result()
    read_back = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)$", str(pr.get("url", "")))
    if not read_back or read_back.group(1).lower() != slug.lower() or read_back.group(2) != number:
        fail(f"the PR read back is not {slug}#{number}")
        return result()
    outside = mo.classify(pr.get("files"), pr.get("changedFiles"), spec)
    facts["monitoring_only"] = not outside
    # The paths first: a PR outside them is no monitoring-only PR, so its cause names the file, never a bot check
    # whose workflow its paths never trigger (2026-12-08: #1778, db/ files only, was refused as "the bot's own check
    # SRE agent / test has not succeeded on every run", a check that cannot run on it).
    if outside and fail(outside):
        return result()
    if collect is None:
        not_ready = monitoring_not_ready(pr, spec["requiredChecks"], monitoring_default_branch(slug))
        if not_ready and fail(not_ready):
            return result()
    else:
        monitoring_not_ready(pr, spec["requiredChecks"], monitoring_default_branch(slug), collect=causes)
    head, branch = str(pr.get("headRefOid") or "").lower(), str(pr.get("headRefName") or "")
    if not FULL_SHA_RE.fullmatch(head) or not branch:
        fail("the PR's head commit could not be read")
        return result()
    facts["head"] = head
    if pinned != head and fail(f"--match-head-commit {pinned[:12]} is not the PR's head {head[:12]}"):
        return result()
    method = monitoring_merge_method(slug, str(pr.get("baseRefName") or ""), command)
    if method and fail(method):
        return result()
    moved = monitoring_base_moves(slug, head, str(pr.get("baseRefName") or ""),
                                  {f.get("path") for f in pr.get("files") or [] if isinstance(f, dict)},
                                  str(payload.get("cwd") or "") or None)
    if moved and fail(moved):
        return result()
    if standing_sre is not None:
        bot_owned = mo.registered_bot_pr(pr, spec)
        worker_owned = mo.session_worker_pr(pr, _own_login(payload.get("cwd")), spec) if not bot_owned else False
        if (not (bot_owned or worker_owned) or pr.get("mergeStateStatus") != "CLEAN"
                or not spec.get("requiredChecks")):
            return False, "the standing SRE order requires the registered bot or authenticated session/worker author, a CLEAN head and named required checks", True
        if worker_owned and (not isinstance(pr.get("labels"), list) or
                             not all(isinstance(label, dict) and isinstance(label.get("name"), str)
                                     for label in pr["labels"])):
            return False, "the worker PR's hold labels could not be read", True
        if any(HOLD_LABEL_RE.search(str(label.get("name") or "")) for label in pr.get("labels") or []
               if isinstance(label, dict)):
            return False, "the PR carries a hold label", True
        if _delegated(payload):
            return False, "a delegated worker cannot merge under the standing SRE order", True
        for change in pr["files"]:
            path = change["path"]
            if ((standing_sre.get("paths") and not mo.matches_any(path, standing_sre["paths"]))
                    or mo.matches_any(path, standing_sre.get("exclude", []))):
                return False, "a changed path falls outside the native standing order", True
        if worker_owned:
            gate_cause = worker_ship_gate_at_head(payload, spec, slug, branch, head)
            if gate_cause:
                return False, gate_cause, True
        return result()
    if session_id(payload) == "unknown":
        fail("the session id is missing, so its gate records cannot be read")
        return result()
    ok, raw = _ledger_read(payload, "gates")
    if not ok:
        fail("this session's ledger could not be read, or a prompt sits in its lock-contention "
             "fallback file")
        return result()
    # Split on the writer's own delimiter only: splitlines() also breaks on U+2028 and other separators
    # a one-line reason may carry, which could turn one BLOCKED record into a forged PASS.
    gates = []
    for line in raw.split("\n"):
        stamp, _, rest = line.partition(" ")
        m = GATE_LINE_RE.match(rest)
        if m and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp):
            gates.append(m.groups() + (stamp,))
    mine = [g for g in gates if g[0] == branch and g[1] == head]
    local_cause = ""
    if not mine:
        older = [g for g in gates if g[0] == branch and g[2] == "PASS"]
        hint = f" (this session's newest PASS for it is on {older[-1][1][:12]})" if older else ""
        local_cause = (f"no gate record from this session is on {branch} at the full head {head[:12]}{hint}. "
                       "Run the monitoring-only bar on this head and record it with intent-ledger.sh gate")
    else:
        status, tier, reason = mine[-1][2], mine[-1][3] or "", mine[-1][4] or ""
        if status != "PASS" or tier not in MONITORING_TIERS or not reason.rstrip().endswith(mo.BAR_PHRASE):
            local_cause = (f"the newest gate record at {head[:12]} is not a light, standard or deep PASS whose "
                           f"reason ends with \"{mo.BAR_PHRASE}\"")
    if local_cause:
        # The overlay's gate owner (a remote worker that ran the stages) counts exactly as on the bot fix path, at
        # the light floor and at or above every tier recorded for the branch (2026-12-07: #1918, #1920 and #1921
        # refused with the PASS sitting on the remote worker; 2026-12-10: a light PASS on a Light-sized SRE PR was
        # refused as "below standard" and the PR waited for Simon's word, against his standing rule).
        remote_ok, remote_cause = (_remote_gate({"gateOwners": spec["gateOwners"]}, slug, branch, head, gates, "light")
                                   if spec.get("gateOwners") else (False, ""))
        if not remote_ok and fail(local_cause + (f"; the gate owner: {remote_cause}" if remote_cause else "")):
            return result()
    # Simon, 25 Nov: "bot fixes are always auto merge": at the bar no message of his or anyone's holds it.
    if _delegated(payload):
        fail("a delegated subagent cannot read the user's answers in the parent's transcript, so it hands "
             "this merge back to the parent session")
    return result()


MONITORING_TIERS = ("light", "standard", "deep")  # the gate tiers that pass a monitoring-only PR at its bar


def _session_gates(payload: dict) -> tuple:
    """(ok, [(branch, head, status, tier, reason, stamp)]) from this session's ledger gate records."""
    ok, raw = _ledger_read(payload, "gates")
    gates = []
    # Split on the writer's own delimiter only, as monitoring_merge does.
    for line in raw.split("\n"):
        stamp, _, rest = line.partition(" ")
        m = GATE_LINE_RE.match(rest)
        if m and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp):
            gates.append(m.groups() + (stamp,))
    return ok, gates


def bot_fix_merge(payload: dict, command: str, words: list) -> tuple:
    """(allowed, cause, declared): an SRE or other monitoring bot's own fix PR that reaches past its declared
    paths merges with no merge word once it passes the full ship gate at its tier. Simon, 2026-12-07: "sre bot
    fixes should me auto merged" (after 18, 19, 23, 24 and 25 Nov). `declared` is True when the repo's
    monitoringOnly entry names botPrs. Allowed only when ALL hold, each read fresh:
      - the command is the one plain monitoring_shape form with a pinned head;
      - the PR's author login equals botPrs.author (a GitHub App login, app/<slug>), its head branch starts
        with botPrs.branchPrefix and lives in the same repository (no fork);
      - monitoring_not_ready passes with no extra required check: open, not a draft, MERGEABLE, CLEAN or
        HAS_HOOKS, review none or APPROVED, based on the default branch, every check SUCCESS or SKIPPED;
      - the merge squashes (monitoring_merge_method) and the pin equals the head;
      - this session's newest gate record for that branch at that exact head is a PASS at a named tier (the
        ship harness's verdict: both judges SHIP or findings fixed, the prod check or replay where it
        applies, CI green), OR a configured remote gate owner's ledger holds one (_remote_gate: the remote
        worker that ran the stages; Simon, 2026-12-07: "it can just ask this here machine to do the merges");
      - the session is not a delegated worker.
    No message is read, as on the monitoring-only path."""
    selector, number, repo = merge_target(words)
    hosted = re.fullmatch(r"(?:https?://)?github\.com/([^/\s]+/[^/\s]+?)(?:\.git)?/?", repo or "")
    named = hosted.group(1) if hosted else (repo or "")
    if not number or not named or NON_LITERAL_RE.search(selector):
        return False, "", False
    try:
        mo = _monitoring_module()
        spec, error = mo.spec_for(named)
    except Exception as exc:
        return False, f"bin/monitoring_only.py could not be loaded ({exc})", False
    if error or not spec or not spec.get("botPrs"):
        return False, "", False
    bot = spec["botPrs"]
    _, slug, pinned, why = monitoring_shape(command.strip())
    if why:
        return False, why, True
    if slug.lower() != named.lower():
        return False, "the command names its repository more than once", True
    pr = monitoring_pr(number, slug)
    read_back = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)$", str(pr.get("url", "")))
    if not read_back or read_back.group(1).lower() != slug.lower() or read_back.group(2) != number:
        return False, f"the PR read back is not {slug}#{number}", True
    branch, head = str(pr.get("headRefName") or ""), str(pr.get("headRefOid") or "").lower()
    if not mo.registered_bot_pr(pr, spec):
        return False, "", False  # not the bot's own PR: the other paths decide, with no bot cause line
    not_ready = monitoring_not_ready(pr, [], monitoring_default_branch(slug))
    if not_ready:
        return False, not_ready, True
    if not FULL_SHA_RE.fullmatch(head):
        return False, "the PR's head commit could not be read", True
    if pinned != head:
        return False, f"--match-head-commit {pinned[:12]} is not the PR's head {head[:12]}", True
    method = monitoring_merge_method(slug, str(pr.get("baseRefName") or ""), command)
    if method:
        return False, method, True
    gate_cause = ship_gate_at_head(payload, bot, slug, branch, head)
    return (False, gate_cause, True) if gate_cause else (True, "", True)


def worker_ship_gate_at_head(payload, spec, slug, branch, head):
    """The newest real gate across local and every declared owner, with later vetoes preserved."""
    if session_id(payload) == "unknown" or _delegated(payload):
        return "the worker merge needs a parent session with readable gate records"
    return all_owner_ship_gate_at_head(payload, spec, slug, branch, head)


def all_owner_ship_gate_at_head(payload, spec, slug, branch, head):
    """Gate facts only. The calling authority path decides whether its actor may enqueue."""
    if session_id(payload) == "unknown":
        return "the session id is missing"
    ok, gates = _session_gates(payload)
    if not ok:
        return "this session's ledger could not be read"
    records = list(gates)
    owners = spec.get("gateOwners") or []
    hc = _hc() if owners else ""
    if owners and not hc:
        return "declared gate owners could not be read without hc"
    for owner in owners:
        more, cause = _owner_records(hc, owner, branch)
        if more is None:
            return cause or "a declared gate owner's records could not be read"
        records.extend(more)
    on_branch = [row for row in records if row[0] == branch]
    on_head = [row for row in on_branch if row[1] == head]
    if not on_head:
        return f"no landing-gate PASS is on the exact worker head {head[:12]}"
    # A same-time veto wins; N/A never supplies a worker's required PASS.
    newest = max(on_head, key=lambda row: (row[5], row[2] != "PASS", TIER_RANK.get(row[3], -1)))
    status, tier = newest[2], newest[3] or ""
    if status != "PASS" or tier not in TIER_RANK:
        return f"the newest worker gate at {head[:12]} is {status} {tier}, not a tiered PASS"
    required = max((TIER_RANK[row[3]] for row in on_branch if row[3] in TIER_RANK), default=-1)
    if TIER_RANK[tier] < required:
        return "the worker's PASS is below a tier already recorded for this branch"
    committed = _head_committed_at(slug, head)
    if not committed or newest[5] < committed:
        return "the worker's PASS does not have a verified timestamp after its head commit"
    return ""


def ship_gate_at_head(payload, spec, slug, branch, head):
    """A real tiered PASS on this exact head, local or from declared gate owners; no N/A waiver."""
    if session_id(payload) == "unknown":
        return "the session id is missing, so its gate records cannot be read"
    ok, gates = _session_gates(payload)
    if not ok:
        return "this session's ledger could not be read"
    mine = [x for x in gates if x[0] == branch and x[1] == head]
    local_cause = ""
    if not mine:
        local_cause = (f"no gate record from this session is on {branch} at the full head {head[:12]}. Run the ship "
                       "gate at the PR's tier on this head and record it with intent-ledger.sh gate")
    else:
        status, tier = mine[-1][2], mine[-1][3] or ""
        if status != "PASS" or tier not in TIER_RANK:
            local_cause = (f"the newest gate record at {head[:12]} is {status} {tier or '(no tier)'}, "
                           "not a PASS at a tier")
    if local_cause:
        remote_ok, remote_cause = _remote_gate(spec, slug, branch, head, gates)
        if not remote_ok:
            return local_cause + (f"; the gate owner: {remote_cause}" if remote_cause else "")
    if _delegated(payload):
        return "a delegated subagent hands this merge back to the parent session"
    return ""


TIER_RANK = {"hotfix": 0, "light": 1, "standard": 2, "deep": 3}
GATE_HEADING_RE = re.compile(r"\A## (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) .* · gate\Z")
WAIVER_MARK = "waived by Simon:"
HC_READ_CAP = 8 * 1024 * 1024  # hc file read gives at most 8 MB: a ledger that fills it may hide newer records


def _gate_records(text: str):
    """[(branch, head, status, tier, reason, stamp)] of every gate record in a whole ledger, any session's, read
    outside prompt fences exactly as intent-ledger.sh's FENCE_AWK reads them; None when the ledger ends inside a
    fence (every record after the opening line is unreadable)."""
    records, fence, mark, insec, stamp = [], 0, "", False, ""
    for raw in text.split("\n"):
        line = raw.lstrip(" ")
        if line[:3] in ("```", "~~~"):
            width = len(line) - len(line.lstrip(line[0]))
            if not fence:
                fence, mark = width, line[0]
                continue
            if line[0] == mark and width >= fence and not line[width:].strip():
                fence = 0
                continue
        if fence:
            continue
        if re.match(r"## \d{4}-", raw):
            m = GATE_HEADING_RE.match(raw)
            insec, stamp = bool(m), (m.group(1) if m else "")
            continue
        g = GATE_LINE_RE.match(raw) if insec else None
        if g:
            records.append(g.groups() + (stamp,))
    return None if fence else records


def _hc() -> str:
    found = shutil.which("hc") or os.path.expanduser("~/.local/bin/hc")
    return found if os.path.isfile(found) and os.access(found, os.X_OK) else ""


def _head_committed_at(slug: str, head: str) -> str:
    """The head commit's committer time (UTC, Z) from GitHub, or "" when unreadable."""
    try:
        p = _run(["gh", "api", f"repos/{slug}/commits/{head}"], capture_output=True, text=True,
                 timeout=min(8, time_left()), env=_gh_env())
        data = json.loads(p.stdout) if p.returncode == 0 else {}
    except OutOfTime:
        raise
    except Exception:
        return ""
    when = str(((data.get("commit") or {}).get("committer") or {}).get("date") or "") if isinstance(data, dict) else ""
    if data.get("sha") != head or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", when):
        return ""
    return when


_HC_READS: dict = {}


def _hc_read(hc: str, machine: str, path: str):
    """`hc file read --on <machine> <path>`, read once per hook run (several gate checks in one run share it).
    Never cached across runs: a copy on disk would be a file an agent can write, and a forged PASS there would
    merge (rules/self-healing-config.md § Safeguard changes, point 3)."""
    key = (machine, path)
    if key not in _HC_READS:
        _HC_READS[key] = _run([hc, "file", "read", "--on", machine, path], capture_output=True, text=True,
                              timeout=min(10, time_left()))
    return _HC_READS[key]


def _waiver(rec) -> bool:
    """A gate record holding Simon's waiver: an N/A whose reason quotes his words ("waived by Simon: <quote>"),
    which intent-ledger.sh gate records only after finding the quote in an ask he typed or in a logged merge
    order ([order <id>], bin/decision_ledger.py quote)."""
    return rec[2] == "N/A" and WAIVER_MARK in (rec[4] or "")


def _vetoes(rec) -> bool:
    """A record that holds a head against an older PASS or waiver: any non-PASS but Simon's own waiver."""
    return rec[2] != "PASS" and not _waiver(rec)


def _owner_records(hc: str, owner: dict, branch: str = "") -> tuple:
    """(records, cause): every gate record in a gateOwners machine's ledger (_gate_records), read with
    `hc file read --on <machine> <ledgerPath>`; records None and a cause when it cannot be read whole.
    For the branch's registered checkout, read its own intent ledger and separate worker ship evidence
    (_worktree_ledger). Keep newer worker vetoes even when the main ledger has an older PASS (#2104's deep gate
    sat in the worker's worktree ledger and the guard said "no gate record at the pinned head")."""
    machine, path = owner["machine"], owner["ledgerPath"]
    records, cause = _ledger_records(hc, machine, path)
    if records is None or not branch:
        return records, cause
    other = _worktree_ledger(hc, machine, path, branch)
    if other and other != path:
        more, _ = _ledger_records(hc, machine, other)
        if more:
            records = sorted(records + more, key=lambda r: r[5])  # newest last across both ledgers, by stamp
    if other:
        proof_path = other[:-len(LEDGER_SUFFIX)] + '/.context/worker-ship-evidence.md'
        proof, _ = _ledger_records(hc, machine, proof_path)
        if proof:
            # Workers attest machine checks; only the existing parent/native-order path can waive them.
            if any(r[2] == 'N/A' or WAIVER_MARK in (r[4] or '') for r in proof):
                return None, f'worker ship evidence on {machine} contains a waiver; only the parent records waivers'
            records = sorted(records + proof,key=lambda r:r[5])
    return records, cause


def _ledger_records(hc: str, machine: str, path: str) -> tuple:
    try:
        p = _hc_read(hc, machine, path)
    except OutOfTime:
        raise
    except Exception:
        p = None
    if p is None or p.returncode != 0 or not p.stdout:
        return None, f"the gate ledger on {machine} could not be read"
    if len(p.stdout.encode()) >= HC_READ_CAP:
        return None, f"the gate ledger on {machine} fills hc's 8 MB read, so newer records may be cut off"
    records = _gate_records(p.stdout)
    if records is None:
        return None, f"the gate ledger on {machine} ends inside a fence, so its records could not be read"
    return records, ""


LEDGER_SUFFIX = "/.context/intent-ledger.md"


def _worktree_ledger(hc: str, machine: str, ledger_path: str, branch: str) -> str:
    """The intent ledger of the worktree that has `branch` checked out in the gate owner's repository (the
    ledgerPath's checkout), read from `git worktree list --porcelain` there by this guard, or ""."""
    if not ledger_path.endswith(LEDGER_SUFFIX):
        return ""
    root = ledger_path[:-len(LEDGER_SUFFIX)]
    try:
        p = _run([hc, "exec", "--on", machine, "git", "-C", root, "worktree", "list", "--porcelain"],
                 capture_output=True, text=True, timeout=min(10, time_left()))
    except OutOfTime:
        raise
    except Exception:
        return ""
    if p.returncode != 0:
        return ""
    tree = ""
    for line in p.stdout.splitlines():
        if line.startswith("worktree "):
            tree = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}" and tree.startswith("/"):
            return tree + LEDGER_SUFFIX
    return ""


def _remote_gate(bot: dict, slug: str, branch: str, head: str, local: list, floor: str = "", found: dict = None,
                 waiver_ok: bool = False) -> tuple:
    """(ok, cause): a gate PASS for branch at head recorded by a botPrs.gateOwners machine, read by this guard with
    `hc file read --on <machine> <ledgerPath>` from the overlay (never from the command, the transcript or a
    relayed message). The newest record there on that exact head is a PASS at a tier, at or above the highest
    tier any record names for the branch, stamped after the head's commit time, with no later non-PASS on that
    head there or in this session's ledger. Any read failure declines, as before this path existed. With waiver_ok
    (Simon's order path only, _gate_pass), a newest record there that is his waiver (_waiver) counts too. A waiver
    on either side is never a veto: the newest record wins (_vetoes)."""
    owners = bot.get("gateOwners") or []
    if not owners:
        return False, ""
    hc = _hc()
    if not hc:
        return False, "the hc command is not installed, so no gate owner's ledger could be read"
    causes, committed = [], None
    for owner in owners:
        machine = owner["machine"]
        records, cause = _owner_records(hc, owner, branch)
        if cause:
            causes.append(cause)
            continue
        on_branch = [r for r in records if r[0] == branch]
        on_head = [r for r in on_branch if r[1] == head]
        if not on_head:
            causes.append(f"no gate record on {machine} is on {branch} at the full head {head[:12]}")
            continue
        last = on_head[-1]
        status, tier, stamp = last[2], last[3] or "", last[5]
        if waiver_ok and _waiver(last):
            veto = [x for x in local if x[0] == branch and x[1] == head and _vetoes(x) and x[5] > stamp]
            if veto:
                causes.append(f"this session recorded {veto[-1][2]} on {head[:12]} after the waiver on {machine}")
                continue
            if found is not None:
                found["reason"] = last[4]
            return True, ""
        if status != "PASS" or tier not in TIER_RANK:
            causes.append(f"the newest gate record on {machine} at {head[:12]} is {status} {tier or '(no tier)'}, "
                          "not a PASS at a tier")
            continue
        later = [r for r in on_head if _vetoes(r) and r[5] > stamp]
        if later:
            causes.append(f"{machine} recorded {later[-1][2]} on {head[:12]} after its PASS")
            continue
        required = max([r[3] for r in on_branch if r[3] in TIER_RANK] + ([floor] if floor in TIER_RANK else []),
                       key=TIER_RANK.get)
        if TIER_RANK[tier] < TIER_RANK[required]:
            causes.append(f"the PASS on {machine} at {head[:12]} is {tier}, below {required}, the tier its records "
                          f"set for {branch}")
            continue
        if committed is None:
            committed = _head_committed_at(slug, head)
        if not committed:
            causes.append(f"the commit time of {head[:12]} could not be read")
            continue
        if stamp < committed:
            causes.append(f"the PASS on {machine} ({stamp}) was recorded before the head was committed ({committed})")
            continue
        veto = [x for x in local if x[0] == branch and x[1] == head and _vetoes(x) and x[5] > stamp]
        if veto:
            causes.append(f"this session recorded {veto[-1][2]} on {head[:12]} after the PASS on {machine}")
            continue
        if found is not None:
            found["reason"] = last[4]
        return True, ""
    return False, "; ".join(causes)


# ---------------------------------------------------------------- the merge decision

MERGING_FLAGS = {"--auto", "--admin", "--merge", "-m", "--squash", "-s", "--rebase", "-r", "--delete-branch", "-d",
                 "--subject", "-t", "--body", "-b", "--body-file", "-F", "--author-email", "-A", "--match-head-commit"}
MERGE_VERB_RE = re.compile(r"\b(?:merg\w*|ship\w*|deploy\w*|land\w*|releas\w*|push\w*|enqueue\w*|go(?:es|ing)? live"
                           r"|roll(?:ing)? (?:it |them )?out)\b", re.I)
# A short message (4 words at most) opening with one of these holds every merge ("wait", "pause for now").
BARE_HOLD_RE = re.compile(r"^\W*(?:stop|hold|wait|pause|cancel|halt|freeze|not now|not yet)\b", re.I)
# What may follow that hold word in a bare hold: nothing, or words that keep it an imperative about the work
# ("hold on", "wait a sec", "stop it", "pause for now", "hold #12"). Anything else describes something:
# "cancel clicked" (2026-12-09: Simon tapping Cancel on a browser's open-in-app prompt during a phone walk) is a
# report of a UI tap, never a hold on merges.
BARE_HOLD_TAIL_RE = re.compile(
    r"(?:\s+(?:off|on|up|now|please|pls|plz|it|that|this|them|all|everything|there|those|these|merging|merges?|"
    r"for now|for a (?:sec|second|moment|minute|bit)|a (?:sec|second|moment|minute|bit)|the (?:merges?|prs?|queue)|"
    r"(?:pr\s*)?#?\d+)\b)*\W*", re.I)


def bare_hold(text: str) -> bool:
    """A whole message of at most 4 words that is a bare hold: a hold word (BARE_HOLD_RE) followed only by
    BARE_HOLD_TAIL_RE words. "wait", "hold on", "stop it", "pause for now" hold; "cancel clicked" does not."""
    flat = " ".join(str(text or "").translate(APOSTROPHES).split())
    m = BARE_HOLD_RE.match(flat)
    return bool(m and len(flat.split()) <= 4 and BARE_HOLD_TAIL_RE.fullmatch(flat[m.end():]))
# A hold aimed at merging: a hold word up to 3 words before a merge verb ("don't merge", "hold off on merging",
# "wait before merging"), "hold off", or a dequeue. A verb inside a slash command ("/sk:ship-…") is not one.
HOLD_MERGE_RE = re.compile(r"\b(?:don't|dont|do not|didn't|didnt|did not|never|stop|hold|wait|pause|cancel|halt|freeze|not yet|not now)"
                           r"(?:\s+\S+){0,3}?\s+(?:merg|ship|deploy|land|releas|enqueue)\w*|\bhold off\b"
                           r"|\b(?:un-?|de-?)queue\w*", re.I)
PR_REF_RE = re.compile(r"(?:#|\bprs?\s*#?\s*|\bpull requests?\s*#?\s*|/pulls?/)(\d+)\b", re.I)
# Words in an order that point at PRs named elsewhere: in the same message, else in the hand-back it answers.
REFERENT_RE = re.compile(r"\b(?:both|all|them|these|those|it|this|that|the prs|yes|ok(?:ay)?|go|do it"
                         r"|(?:the\s+)?(?:\d+|two|three)\s+(?:prs|pull requests))\b", re.I)
# A whole reply that only says yes ("yes", "yep do it", "go ahead"): an order for the PRs the hand-back it answers
# asked a merge word for, only while that ask is the newest hand-back (AskList.fresh).
# A short affirmative answering a merge ask (2026-12-03: "put it back ofc" answered "type merge #1712 so I can put
# #1712 back in the queue" and was refused).
_AFFIRM = (r"yes|yep|yeah|yup|ok(?:ay)?|sure|go(?: ahead| for it)?|do it|please do|yes please|put (?:it|them) back"
           r"|of course|ofc|absolutely|sounds good|merge it|please")
AFFIRM_RE = re.compile(rf"^\W*(?:{_AFFIRM})(?:\W+(?:{_AFFIRM}|merge|thanks|thx))*\W*$", re.I)
QUESTION_RE = re.compile(r"^\W*(?:(?:so|ok|okay|and|but|then)\W+)?(?:should|shall|can|could|would|is|are|was|what|why|how|which|who|does|did"
                         r"|do (?:we|you|i))\b", re.I)
# A sentence that defines or generalises merging ("a deploy/merge means merge", "merging is", "a merge should",
# "when you merge") states a rule, not an order, so its referent never stands in for a PR.
DEFINITION_RE = re.compile(r"\b(?:means|meant)\b|\bwhen(?:ever)?\s+(?:you|i|we|they)\s+(?:\S+\s+){0,2}"
                           r"(?:merg|deploy|ship|land)|\b(?:merg|deploy|ship|land)\w*(?:/\w+)?\s+(?:is|are|should|must"
                           r"|has to|have to|needs? to)\b", re.I)
# Where an imperative merge verb starts its clause: the sentence start, a comma or colon, or a joining word.
CLAUSE_START_RE = re.compile(r"(?:^|[,;:(]|\b(?:and|then|so|now|please|pls|just))\W*$", re.I)
APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "“": '"', "”": '"'})


def names_pr(text: str, number: str) -> bool:
    n = number.lstrip("0") or "0"
    return bool(re.search(rf"(?:#|\bprs?\s*#?\s*|\bpull requests?\s*#?\s*|/pulls?/|\bmerge\s+)0*{n}(?!\d)", text, re.I)
                or (len(n) >= 3 and re.search(rf"(?<![\w.#/:-]){n}(?![\w:]|\.\d)", text)))


def _gives_order(sentence: str) -> bool:
    """A merge verb used as one: not past tense, not a noun after a determiner ("the merge guard"), not
    negated, in a sentence that is not a question."""
    if sentence.rstrip().endswith("?") or QUESTION_RE.match(sentence):
        return False
    return any(_verb_orders(sentence, m) for m in MERGE_VERB_RE.finditer(sentence))


def _verb_orders(sentence: str, m) -> bool:
    """This merge-verb match is used as one: not past tense, not negated, not a noun after a determiner, not
    inside a retraction ("i didn't tell you to merge them all")."""
    return (not m.group(0).lower().endswith("ed") and not _negated_before(sentence, m.start())
            and not re.search(r"(?:\b(?:the|a|an|this|that|my|our|your|its)\W+|[/:-])$", sentence[:m.start()], re.I)
            and not RETRACTED_BEFORE_RE.search(sentence[:m.start()].translate(APOSTROPHES)))


RETRACTED_BEFORE_RE = re.compile(r"\b(?:didn'?t|did not|never)\s+(?:tell|told|ask|asked|say|said|want|wanted)\b"
                                 r"[^.!?\n]{0,24}$", re.I)


def _referent_order(sentence: str) -> bool:
    """A sentence naming no PR orders by referent only as an imperative aimed at it: a merge verb within 3 words
    of a referent ("merge it", "yes merge", "go ahead and merge", "do that and merge") or starting its clause
    ("then merge if it's ok"), in a sentence that does not define or generalise merging (DEFINITION_RE)."""
    if DEFINITION_RE.search(sentence) or not REFERENT_RE.search(sentence):
        return False
    for m in MERGE_VERB_RE.finditer(sentence):
        before, after = sentence[:m.start()], sentence[m.end():]
        near = " ".join(before.split()[-3:] + after.split()[:3])
        if not _verb_orders(sentence, m):
            continue
        if REFERENT_RE.search(near) or CLAUSE_START_RE.search(before):
            return True
    return False


def orders(text: str, number: str, asked: set) -> bool:
    """One sentence of this typed message orders #N merged: by its number, or by a referent ("both", "it")
    while the message names #N, or names no PR and answers a hand-back that asked a merge word for #N. A
    referent counts only in an imperative aimed at it (_referent_order)."""
    text = text.translate(APOSTROPHES)
    if number in asked and len(asked) == 1 and getattr(asked, "fresh", True) and AFFIRM_RE.match(text.strip()):
        return True  # a bare affirmative orders only an ask that named exactly one PR
    covered = names_pr(text, number) or (not PR_REF_RE.search(text) and number in asked)
    return any(_gives_order(s) and (names_pr(s, number) or (covered and _referent_order(s)))
               for s in re.split(r"(?<=[.!?;])\s+|\n+", text) if s.strip())


def holds(text: str, number: str) -> bool:
    """A typed message that holds merging #N, as narrow as the order rule: a short standalone hold ("wait",
    "pause for now"), "hold #N", or a hold aimed at merging (HOLD_MERGE_RE) for #N or no PR in particular.
    A hold word about other work ("doesn't stop till it works", "stop the bot posting alerts") never holds, and
    neither does a question: "did i already approve all those merges before if so then fix config to stop asking
    to merge" (2026-12-08) asks about his approval and holds nothing."""
    text = text.translate(APOSTROPHES)
    n = number.lstrip("0") or "0"
    told = " ".join(s for s in SENTENCE_SPLIT_RE.split(text)
                    if s.strip() and not s.rstrip().endswith("?") and not QUESTION_RE.match(s))
    if bare_hold(told) or re.search(
            rf"\b(?:hold|pause|freeze|stop)\s+(?:off\s+)?(?:on\s+)?(?:pr\s*)?#?0*{n}(?!\d)", told, re.I):
        return True
    return bool(_hold_on_merging(told) and (names_pr(told, number) or not PR_REF_RE.search(told)))


MERGE_NOUN_RE = re.compile(r"\b(?:the|a|an|this|that|my|our|your|its|each|every)\s+(?:\w+\s+)?$", re.I)


def _hold_on_merging(text: str) -> bool:
    """A HOLD_MERGE_RE match whose merge word is a verb: "wait for the merge cycle" (a noun after a determiner, Simon
    on 2026-12-07 going to sleep) holds nothing, "don't merge it" and "hold off" do."""
    for m in HOLD_MERGE_RE.finditer(text):
        verb = re.search(r"(?:merg|ship|deploy|land|releas|enqueue)\w*$", m.group(0), re.I)
        if verb and ASKING_RE.search(m.group(0)) and not re.match(r"(?:didn'?t|didnt|did not|never)\b", m.group(0), re.I):
            continue  # "stop asking to merge": the hold aims at the asking, not the merge
        if verb and MERGE_MODIFIER_RE.match(text, m.end()):
            continue  # "those don't need merge word": a noun compound about the order, not a hold on merging
        if not verb or not MERGE_NOUN_RE.search(text[:m.start() + verb.start()]):
            return True
    return False


# A merge word used as a modifier of a noun about Simon's order ("merge word", "merge order", "merge approval"):
# "also ensure to automerge my sre bot fixes prs those don't need merge word" (2026-12-10) widened his orders and
# was read as a hold on #2104. "pause merge queue" still holds: the queue is the merging itself.
MERGE_MODIFIER_RE = re.compile(r"\s+(?:words?|orders?|approvals?|asks?|requests?|buttons?|commands?)\b", re.I)


ASKING_RE = re.compile(r"\b(?:ask\w*|tell\w*|tellin\w*|prompt\w*|request\w*|making me|make me|bother\w*|repeat\w*)\b",
                       re.I)


def _unnamed_order(text: str) -> bool:
    """An imperative merge aimed at a referent ("merge it", "just do it all and merge it") in a message naming no PR."""
    text = text.translate(APOSTROPHES)
    return not PR_REF_RE.search(text) and any(
        _gives_order(s) and _referent_order(s) for s in re.split(r"(?<=[.!?;])\s+|\n+", text) if s.strip())


def _hold_scope_covers(text: str, asked: set, number: str) -> bool:
    """A hold covers #N when it names #N, or names no PR and is a short bare hold ("wait") or was given with no
    merge list in view; a hold given against a merge list that lacks #N was scoped to those PRs."""
    if PR_REF_RE.search(text):
        return names_pr(text, number) or bare_hold(text)
    return not asked or number in asked or bare_hold(text)


def words_allow(number: str, window: list) -> tuple:
    """(allowed, cause): the newest of Simon's typed messages that mentions merging #N decides. An order names
    #N (or a referent that reaches it, or an unnamed "merge it" once he has named #N in any typed message); a
    hold decides only when its scope covers #N. A later order clears an earlier hold."""
    # Only Simon naming #N lets a later bare "merge it" reach it; a PR the assistant once asked about is reached
    # only by a reply to that ask (orders(), the ask list each message answers).
    named = any(names_pr(t, number) for t, a, _ in window)
    for text, asked, _ in reversed(window):
        if orders(text, number, asked) or (named and _unnamed_order(text)):
            return True, ""
        if holds(text, number) and _hold_scope_covers(text, asked, number):
            return False, f"the user's later message (\"{' '.join(text.split())[:80]}\") holds merging"
    return False, f"no message the user typed says merge #{number}"


# An explicit order: "merge" or "automerge" opening its clause, optionally after lead words ("ok merge 1913",
# "also automerge", "go ahead and merge"), naming the PR in the same sentence.
EXPLICIT_VERB_RE = re.compile(r"\b(?:auto[- ]?)?merge\b", re.I)
ORDER_LEAD_RE = re.compile(r"\A\W*(?:(?:ok(?:ay)?|also|yes|yeah|yep|so|then|now|please|pls|just|and|right|great|cool"
                           r"|go ahead and|you can|i want you to|i told you to|let'?s)\W+)*\Z", re.I)
# "merge" used as a noun or adjective, or merging something else into the PR: never an order to merge it.
NOT_AN_ORDER_AFTER_RE = re.compile(r"\A[\s-]*(?:ready|readiness|able|queue[ds]?|conflicts?|guard|state|status|commits?"
                                   r"|order|button|requests?|words?|checks?|gate|prep|window|main|master|origin"
                                   r"|upstream|base|the base)\b", re.I)
REFERENT_AFTER_RE = re.compile(r"\A\W*(?:it|this|that|them|both|these|those)\b", re.I)
# A condition the bar satisfies: "merge if ready", "once it's ready just merge it", "when you're done, merge".
CONDITIONAL_RE = re.compile(r"\b(?:if|when|whenever|once|after|before|as soon as)\b[^.!?\n]{0,48}?\b(?:ready|green|done"
                            r"|finish\w*|pass\w*|safe|clean|complete\w*|good|works?)\b", re.I)
PR_NUMBERS_RE = re.compile(r"(?:#|/pulls?/|\bprs?\s*#?\s*)(\d+)\b|(?<![\w.#/:%$-])(\d{3,6})(?![\w:%]|\.\d)", re.I)
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
# A condition the bar does not prove: "merge #1785 If it makes the interface consistent, and it, was a legitimate
# regression, and it was not intentional", "merge <url> But ensure that it does not regress the happy paths"
# (2026-12-08). Each clause needs its own entry in the gate PASS reason's "conditions met:" list (order_conditions).
CONDITION_OPEN_RE = re.compile(r"\b(?:if|when|whenever|once|after|before|as soon as|as long as|so long as|provided|assuming"
                               r"|unless|ensure|make sure)\b", re.I)
BAR_WORDS = frozenset("""if when whenever once after as soon it its s re ve is are they you we the all ci check checks
checked test tests tested gate ready green done finish finished pass passes passed passing safe clean complete
completed good works work verified reviewed just merge merged auto automerge in this then and ok okay please go ahead
so now their his her""".split())
CONDITION_SPLIT_RE = re.compile(r"\s*,?\s*\band\b\s*|\s*;\s*", re.I)
CONDITIONS_MET_RE = re.compile(r"\bconditions? met:\s*(.+)", re.I)
# What lets a merge word bind: a referent or "all". "merge v", "ok merge" name none (2026-12-08: "merge v" was
# read as all six listed PRs and two were queued before "wait i didn't tell you to merge them all").
BARE_OBJECT_RE = re.compile(r"\b(?:all|both|it|this|that|them|these|those|everything|each)\b", re.I)


def _bar_only(text: str) -> bool:
    return set(re.findall(r"[a-z]+", text.lower())) <= BAR_WORDS


def order_conditions(quote: str) -> list:
    """The conditions an order sets beyond the bar, one per clause: [] for "merge #N", "merge if ready <url>" or
    "when you're done, merge this in"; three for "merge #1785 If it makes the interface consistent, and it, was a
    legitimate regression, and it was not intentional"."""
    flat = str(quote or "").translate(APOSTROPHES)
    m = CONDITION_OPEN_RE.search(flat)
    if not m:
        return []
    text = flat[m.start():]
    if _bar_only(re.sub(r"https?://\S+|#\d+|\b\d+\b", " ", text)):
        return []
    return [p.strip(" ,.") for p in CONDITION_SPLIT_RE.split(text) if p.strip(" ,.") and not _bar_only(p)]


def conditions_unmet(reason: str, conditions: list) -> str:
    """"" when the gate PASS reason records each condition met ("conditions met: <entry>; <entry>", one entry per
    condition, none 'not met'), else why not."""
    if not conditions:
        return ""
    m = CONDITIONS_MET_RE.search(reason or "")
    entries = [e for e in re.split(r"\s*;\s*", m.group(1)) if e.strip(" .")] if m else []
    if m and re.search(r"\b(?:not met|unmet)\b", m.group(1), re.I):
        return "the gate PASS records a condition of your order as not met"
    if len(entries) < len(conditions):
        return (f"the gate PASS records {len(entries)} of the {len(conditions)} conditions in your order as met "
                f"(end the gate reason with `conditions met: <one entry per condition, ; between>` for: "
                f"{'; '.join(c[:60] for c in conditions)})")
    def subject(text):
        text = re.sub(r"^only\s+(?=after\b|when\b|if\b|once\b)", "", text.strip(), flags=re.I)
        words = re.findall(r"[a-z0-9]+", text.lower())
        ignore = set("if when whenever once after that the a an it its s is are was were makes of them out case".split())
        equivalent = {'approves':'approve','approved':'approve','erroring':'error'}
        return [equivalent.get(word,word) for word in words if word not in ignore]
    for condition in conditions:
        wanted = subject(condition)
        for i,entry in enumerate(entries):
            stated = subject(entry)
            detail = stated[len(wanted):]
            if (wanted and stated[:len(wanted)]==wanted and
                    (not detail or detail[0] in {'per','across','from','via','at','by','on'}) and
                    not set(detail) & {'not','never','no','pending','unmet','failed','denied'}):
                entries.pop(i)
                break
        else:
            return f"the gate PASS must attest the condition in your order: {condition}"
    return ""


def bare_merge_word(text: str) -> bool:
    """A whole typed message of at most 3 words that orders a merge and names no PR number, link, referent or "all"
    ("merge v", "ok merge", "yes merge"). It binds to nothing; the agent asks which PR. A longer order that
    describes the work ("ok when you are done auto merge") is the decision ledger's to bind."""
    flat = " ".join(str(text or "").translate(APOSTROPHES).split())
    if (not flat or len(re.findall(r"[A-Za-z]+", flat)) > 3 or PR_NUMBERS_RE.search(flat) or "/pull/" in flat
            or BARE_OBJECT_RE.search(flat) or flat.endswith("?") or QUESTION_RE.match(flat)):
        return False
    return any(_verb_orders(flat, m) for m in EXPLICIT_VERB_RE.finditer(flat))


def bare_cause(text: str) -> str:
    return (f"your message (\"{' '.join(text.split())[:60]}\") names no PR number, link or 'all', so it orders no "
            "merge: ask the user which PR (one AskUserQuestion listing the PRs in question)")


# PR refs written before the verb ("#2116 merge when ready", "<url> merge if ready", "2116 and 2128 merge").
LEADING_REFS_RE = re.compile(r"(?:https?://\S+/pull/\d+\S*|(?:\bprs?\s*)?#\d+|(?<![\w.])\d{3,6}(?![\w.])|,|&|\band\b)",
                             re.I)


def explicit_order(text: str, number: str) -> str:
    """The sentence of one typed message that orders #N merged in the imperative, else "". "merge" (or "automerge")
    opens its clause (after lead words such as "ok", "also"), is not negated, not a question and not a noun
    ("merge ready", "merge queue", "merge main into"); the sentence names #N and does not exclude it ("merge #1877
    and #1735", "merge if ready <url>", "merge #1848 #1649 #1857"), or the message names #N and no other number
    and the verb takes a referent ("1656 ... when you're done, merge this in"). Unlike words_allow, a referent
    never reaches a PR another message named. The sentence is returned from the original text (the ledger's
    quote)."""
    flat = text.translate(APOSTROPHES)
    n = number.lstrip("0") or "0"
    only_this = {(a or b).lstrip("0") for a, b in PR_NUMBERS_RE.findall(flat)} == {n}
    for raw, s in zip(SENTENCE_SPLIT_RE.split(text), SENTENCE_SPLIT_RE.split(flat)):
        if not s.strip() or s.rstrip().endswith("?") or QUESTION_RE.match(s):
            continue
        if re.search(rf"\b(?:not|except|excluding|apart from|other than|without|but)\W+(?:pr\s*)?#?0*{n}(?!\d)", s, re.I):
            continue
        named = names_pr(s, number)
        for m in EXPLICIT_VERB_RE.finditer(s):
            before, after = s[:m.start()], s[m.end():]
            if not _verb_orders(s, m) or NOT_AN_ORDER_AFTER_RE.match(after):
                continue
            if not (ORDER_LEAD_RE.match(before) or CLAUSE_START_RE.search(before)
                    or (named and ORDER_LEAD_RE.match(LEADING_REFS_RE.sub(" ", before)))):
                continue  # "#2116 merge when ready", "<url> merge it": the PR named first, then the verb
            if named or (only_this and REFERENT_AFTER_RE.match(after)):
                return " ".join(raw.split())
    return ""


def _held_after(number: str, window: list, at: int) -> str:
    """The cause of a typed hold on #N after message `at` with no explicit order after it, else ""."""
    for text, asked, _ in reversed(window[at + 1:]):
        if explicit_order(text, number):
            return ""
        if holds(text, number) and _hold_scope_covers(text, asked, number):
            return f"the user's later message (\"{' '.join(text.split())[:80]}\") holds merging"
    return ""


def standing_order(number: str, window: list, pr: dict, where, session: str = "") -> dict:
    """Simon's newest standing order for #N: his explicit typed order (explicit_order), or the decision ledger's
    pending or queued decision for #N (bin/decision_ledger.py decision_for, re-found in a typed message). {} when
    there is none; {"hold": cause} when a later typed message holds it. Otherwise {at, quote, when, conditional,
    head}: the message index, its words, its transcript time, whether the bar is its condition, and the head the
    ledger recorded when he gave it ("" when unknown). An order stands across merge-queue ejections and benign
    head moves (order_at_head); it is never spent by a `gh pr merge` that did not merge."""
    found = None
    for i in range(len(window) - 1, -1, -1):
        sentence = explicit_order(window[i][0], number)
        if sentence:
            found = {"at": i, "quote": sentence, "head": "",
                     "conditional": bool(CONDITIONAL_RE.search(sentence) or order_conditions(sentence))}
            break
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
        import decision_ledger
        # bind=False: a logged order is read with no model call, so it decides before any time runs out (2026-12-08:
        # #1350's re-queue timed out behind decision-bind calls for unrelated descriptive orders).
        logged = decision_ledger.decision_for(decision_ledger.root_of(where or os.getcwd()), number,
                                              [t for t, _, _ in window], pr, bind_ok=False, session=session)
    except OutOfTime:
        raise
    except Exception:
        logged = None
    if logged:
        quote = " ".join(str(logged.get("quote") or "").lower().split())
        hits = [i for i, (t, _, _) in enumerate(window) if quote and quote in " ".join(t.lower().replace("\u2019", "'").split())]
        # An order typed in another session has no message here: every message here may still hold it (at -1).
        hits = hits or ([-1] if session and logged.get("session") and logged.get("session") != session else [])
        if hits and (not found or hits[-1] >= found["at"]):
            found = {"at": hits[-1], "quote": logged.get("quote", ""), "head": str(logged.get("head") or ""),
                     "logged_at": str(logged.get("carried_at") or logged.get("ts") or ""),
                     "carried_from": list(logged.get("carried_from") or []),
                     "conditional": str(logged.get("condition") or "now").lower() not in ("now", "")
                     or bool(CONDITIONAL_RE.search(str(logged.get("quote") or "")))
                     or bool(order_conditions(str(logged.get("quote") or "")))}
    if not found:
        return {}
    # A carried order (decision_ledger.py carry: the PR it named was closed and replaced) is held by a typed hold on
    # the replacement or on any PR it was carried from.
    for n in [number] + found.get("carried_from", []):
        held = _held_after(n, window, found["at"])
        if held:
            return {"hold": held}
    times = getattr(window, "times", [])
    found["when"] = times[found["at"]] if 0 <= found["at"] < len(times) else found.get("logged_at", "")
    return found


def _haiku(kind: str, data: dict) -> dict:
    """The shared Haiku step's verdict (bin/haiku_judge.py), bounded by this hook's own budget; {} when there is no
    time left or the helper fails, so the caller keeps its keyword result."""
    try:
        budget = min(8.0, time_left(2.5) - 1.5)
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
        import haiku_judge
        return haiku_judge.judge(kind, data, timeout=budget)
    except Exception:
        return {}


def judged_merge(number: str, window: list, pr: dict = None) -> tuple:
    """(allowed, cause) for merging #N. The keyword rule (words_allow) is the prefilter and the fallback: every typed
    message that mentions merging, names #N, answers a hand-back asking for #N or holds is sent, newest 12, to the
    Haiku step, whose verdict decides, plus the 3 typed messages after each (an order that describes the work, "the
    one you're working on now", is explained there). `pr` ({title, headRefName}) lets the judge match such a
    description to this PR. Its input is Simon's typed text only (typed_messages), never assistant text."""
    allowed, cause = words_allow(number, window)
    # Simon's own reply to a hand-back that asked a merge word for #N ("merge both", "yes" right after the ask)
    # is his order for exactly the PRs that ask named; the judge does not overrule it (the fix for "merge both"
    # refused twice, 2026-12-02). words_allow has already let any later hold win.
    if allowed and any(number in asked and orders(t, number, asked) for t, asked, _ in window):
        return True, ""
    if not allowed and "holds merging" in cause:
        return False, cause  # his newest typed word on #N is a hold or retraction: no judge verdict overrules it
    # A merge word that names no PR ("merge v") binds to nothing: never passed to the judge, and when it is his
    # newest merge message the agent asks which PR (2026-12-08: read as all six listed PRs).
    bare = {i for i, (t, asked, _) in enumerate(window) if bare_merge_word(t) and not orders(t, number, asked)}
    said = [i for i, (t, _, _) in enumerate(window) if MERGE_VERB_RE.search(t)]
    if said and said[-1] in bare:
        return False, bare_cause(window[said[-1]][0])
    hit = [i not in bare and (names_pr(t, number) or number in asked or bool(
        MERGE_VERB_RE.search(t) or bare_hold(t) or HOLD_MERGE_RE.search(t)))
           for i, (t, asked, _) in enumerate(window)]
    if not any(hit):
        return allowed, cause
    keep = [any(hit[max(0, i - 3):i + 1]) and i not in bare for i in range(len(window))]
    messages = [{"text": t[:1500], "answers_merge_ask": number in asked}
                for (t, asked, _), k in zip(window, keep) if k][-12:]
    data = {"pr": number, "messages": messages}
    if isinstance(pr, dict) and (pr.get("title") or pr.get("headRefName")):
        data["pr_title"] = str(pr.get("title") or "")[:300]
        data["pr_branch"] = str(pr.get("headRefName") or "")[:200]
    verdict = _haiku("merge-order", data)
    if verdict.get("ok") is True:
        return True, ""
    if verdict.get("ok") is False:
        return False, f"the user's messages give no standing merge order for #{number} ({verdict.get('reason', '')})"
    return allowed, cause


def _gh_json(args: list, where, slug: str):
    p = _run(["gh", *args, *(["--repo", slug] if slug else [])], cwd=where or None, capture_output=True, text=True,
             timeout=min(6, time_left()))
    return json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else None


def followup_merge(number: str, window: list, pr: dict, where, slug: str) -> tuple:
    """(allowed, cause) for a follow-up fix PR of a finish-line run (bin/decision_ledger.py followup_for): Simon's
    typed finish-line order for the original #N, logged from his prompt before this PR opened, grants it while #N
    is merged, fewer than FOLLOWUP_MAX follow-ups of #N merged and no later typed message holds. The PR's own
    'Follow-up fix for #N' line only binds it to #N. (False, "") when it is no follow-up."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
        import decision_ledger
        found = decision_ledger.followup_for(decision_ledger.root_of(where or os.getcwd()), number,
                                             [t for t, _, _ in window], pr)
        if not found:
            return False, ""
        original = found["original"]
        quote = " ".join(found["quote"].lower().split())
        at = max(i for i, (t, _, _) in enumerate(window) if quote in " ".join(t.lower().replace("\u2019", "'").split()))
        for text, asked, _ in window[at + 1:]:
            if (holds(text, number) and _hold_scope_covers(text, asked, number)) or (
                    holds(text, original) and _hold_scope_covers(text, asked, original)):
                return False, f"the user's later message (\"{' '.join(text.split())[:80]}\") holds merging"
        state = (_gh_json(["pr", "view", original, "--json", "state"], where, slug) or {}).get("state")
        if state != "MERGED":
            return False, f"follow-up of #{original}, which is {str(state or 'unreadable').lower()}, not merged"
        merged = _gh_json(["pr", "list", "--state", "merged", "--limit", "20", "--json", "number", "--search",
                           f'"Follow-up fix for #{original}" in:body'], where, slug)
        if merged is None:
            return False, f"the merged follow-ups of #{original} could not be counted"
        done = [str(r.get("number")) for r in merged if isinstance(r, dict) and str(r.get("number")) != number]
        if len(done) >= decision_ledger.FOLLOWUP_MAX:
            return False, (f"#{original} already has {len(done)} merged follow-up fixes, the finish-line limit; "
                           "flag it to the user")
        return True, ""
    except OutOfTime:
        raise
    except Exception:
        return False, ""


def logged_merge(number: str, window: list, pr: dict, where) -> tuple:
    """(allowed, cause) from the decision ledger (bin/decision_ledger.py): an unsuperseded merge decision the
    hook logged from Simon's typed prompt, bound to #N, whose quote is in a message he typed, with no later typed
    message holding it. (False, "") when there is none; the words and judged rules then decide."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
        import decision_ledger
        found = decision_ledger.decision_for(decision_ledger.root_of(where or os.getcwd()), number,
                                             [t for t, _, _ in window], pr)
        if not found:
            # A decision Simon typed in the Orchestrator, relayed to this worker as a verified token
            # (decision_ledger.py forward/receive), never as relayed text. A later typed hold here still wins.
            got = re.search(r"github\.com/([^/]+/[^/]+)/pull/", str((pr or {}).get("url", "")))
            relayed = decision_ledger.relayed_for(number, got.group(1)) if got else None
            if not relayed:
                return False, ""
            for text, asked, _ in window:
                if holds(text, number) and _hold_scope_covers(text, asked, number):
                    return False, f"the user's message (\"{' '.join(text.split())[:80]}\") holds merging"
            return True, ""
        quote = " ".join(found["quote"].lower().split())
        hits = [i for i, (t, _, _) in enumerate(window) if quote in " ".join(t.lower().replace("\u2019", "'").split())]
        at = max(hits) if hits else -1  # an order logged in another session holds no message here
        for text, asked, _ in window[at + 1:]:
            if any(holds(text, n) and _hold_scope_covers(text, asked, n) for n in [number] + list(found.get("carried_from") or [])):
                return False, f"the user's later message (\"{' '.join(text.split())[:80]}\") holds merging"
        return True, ""
    except Exception:
        return False, ""


MIGRATION_STAMP_RE = re.compile(r"(?<![0-9])\d{14}(?=_)")
MANIFEST_NAME = "MANIFEST.txt"
RESTAMP_COMMITS_MAX = 5  # non-merge commits read one by one after an order; more decline


def _changed_lines(patch) -> list:
    """The + and - lines of a patch with every 14-digit migration stamp blanked, or None without a patch."""
    if not isinstance(patch, str):
        return None
    return [MIGRATION_STAMP_RE.sub("<stamp>", ln) for ln in patch.split("\n") if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]


def _own_diff(slug: str, base: str, sha: str):
    """{path: lines} of the PR's own change at sha against its base (GitHub's three-dot compare, so the base is the
    merge base): only + and - lines, so context and hunk offsets a main merge moved do not count. Migration stamps
    are blanked (a restamp is a rename) and a MANIFEST.txt is left out (a restamp rewrites it). None when the compare
    cannot be read whole."""
    data = _gh_json(["api", f"repos/{slug}/compare/{quote(base, safe='')}...{sha}"], None, "")
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or len(files) >= 300:
        return None
    out = {}
    for f in files:
        path = str((f or {}).get("filename") or "") if isinstance(f, dict) else ""
        if not path:
            return None
        if path.rsplit("/", 1)[-1] == MANIFEST_NAME:
            continue
        lines = _changed_lines(f.get("patch"))
        out[MIGRATION_STAMP_RE.sub("<stamp>", path)] = lines if lines is not None else ["blob " + str(f.get("sha") or "")]
    return out


def _pure_restamp(slug: str, sha: str) -> bool:
    """True when one non-merge commit only restamps migrations: it touches MANIFEST.txt files and migration files
    whose paths and + / - lines are equal once their 14-digit stamps are blanked."""
    data = _gh_json(["api", f"repos/{slug}/commits/{sha}"], None, "")
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or not files or len(files) >= 300:
        return False
    for f in files:
        if not isinstance(f, dict):
            return False
        path, old = str(f.get("filename") or ""), str(f.get("previous_filename") or "")
        if path.rsplit("/", 1)[-1] == MANIFEST_NAME:
            continue
        if f.get("status") == "renamed" and MIGRATION_STAMP_RE.search(path) and old and \
                MIGRATION_STAMP_RE.sub("<stamp>", old) == MIGRATION_STAMP_RE.sub("<stamp>", path):
            lines = _changed_lines(f.get("patch")) if f.get("patch") is not None else []
            if lines is None or sorted(x[1:] for x in lines if x[:1] == "-") != sorted(x[1:] for x in lines if x[:1] == "+"):
                return False
            continue
        lines = _changed_lines(f.get("patch"))
        if lines is None or sorted(x[1:] for x in lines if x[:1] == "-") != sorted(x[1:] for x in lines if x[:1] == "+"):
            return False
    return True


def _after_order(number: str, pr: dict, order: dict) -> dict:
    """The PR's commits after the head Simon ordered merged: {slug, base, head, shas, at, later}, or {"unread": cause}
    when the PR or its commits cannot be read. The order point is the ledger's recorded head, else the newest commit
    committed before he typed the order."""
    got = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)/?$", str(pr.get("url", "")))
    head, base = str(pr.get("headRefOid") or "").lower(), str(pr.get("baseRefName") or "")
    if not got or got.group(2) != str(number) or not FULL_SHA_RE.fullmatch(head) or not base:
        return {"unread": "the PR could not be read back"}
    slug = got.group(1)
    commits = []
    for page in (1, 2, 3):
        rows = _gh_json(["api", f"repos/{slug}/pulls/{number}/commits?per_page=100&page={page}"], None, "")
        if not isinstance(rows, list):
            return {"unread": "the PR's commits could not be read"}
        commits += [c for c in rows if isinstance(c, dict)]
        if len(rows) < 100:
            break
    else:
        return {"unread": "the PR has more commits than one read covers"}
    shas = [str(c.get("sha") or "").lower() for c in commits]
    if not shas or shas[-1] != head:
        return {"unread": "the PR's commits do not end at its head"}
    ordered = str(order.get("head") or "").lower()
    if ordered:
        if ordered not in shas:
            # The ordered head left the PR (a rebase or force push): every commit now on it is read for its author.
            return {"slug": slug, "base": base, "head": head, "shas": shas, "at": -1, "later": commits}
        at = shas.index(ordered)
    else:
        try:
            given = datetime.datetime.fromisoformat(str(order.get("when") or "").replace("Z", "+00:00"))
            given = given if given.tzinfo else given.astimezone()
            dates = [datetime.datetime.fromisoformat(str(((c.get("commit") or {}).get("committer") or {}).get("date"))
                                                     .replace("Z", "+00:00")) for c in commits]
        except (TypeError, ValueError):
            return {"unread": "the order's time or the commit times could not be read"}
        before = [i for i, d in enumerate(dates) if d <= given]
        if not before:
            return {"unread": "no commit on the PR predates the order"}
        at = before[-1]
    return {"slug": slug, "base": base, "head": head, "shas": shas, "at": at, "later": commits[at + 1:]}


def benign_move(hist: dict) -> tuple:
    """(verdict, cause) for the commits after the order (_after_order): True when every one is a 2-parent merge or a
    pure migration restamp and the PR's own diff against its base is the same at both heads (migration stamps and
    MANIFEST.txt aside), so no new gate is needed; False with the commit or file that changed; None when unreadable."""
    later, slug, base = hist["later"], hist["slug"], hist["base"]
    if hist["at"] < 0:
        return False, "the head the order was given on is no longer on the PR"
    plain = [c for c in later if len(c.get("parents") or []) != 2]
    if len(plain) > RESTAMP_COMMITS_MAX:
        return False, f"{len(plain)} non-merge commits came after the order"
    for c in plain:
        if not _pure_restamp(slug, str(c.get("sha") or "")):
            return False, f"commit {str(c.get('sha'))[:12]} came after the order and is neither a merge nor a restamp"
    then, now = _own_diff(slug, base, hist["shas"][hist["at"]]), _own_diff(slug, base, hist["head"])
    if then is None or now is None:
        return None, "the PR's diff against its base could not be read whole"
    if then != now:
        changed = sorted(k for k in set(then) | set(now) if then.get(k) != now.get(k))
        return False, f"the commits after the order change the PR's own diff ({', '.join(changed[:3])})"
    return True, ""


def _own_login(where) -> str:
    """The gh account this config's agents commit and merge as (Simon's), lowercased; "" when unreadable."""
    return str((_gh_json(["api", "user"], where, "") or {}).get("login") or "").lower()


def _foreign_commits(later: list, me: str) -> list:
    """The commits after the order that this config's agents did not make: neither their GitHub author nor their
    committer is the gh account (Simon's, which every session and remote worker of his commits as). A commit whose
    email maps to no GitHub account counts as foreign."""
    return [c for c in later if me not in {str((c.get(k) or {}).get("login") or "").lower()
                                         for k in ("author", "committer")}]


def _who(c: dict) -> str:
    return str((c.get("author") or {}).get("login") or ((c.get("commit") or {}).get("author") or {}).get("name")
               or "an unknown author")


def _check_passed(c: dict) -> bool:
    if "state" in c and "status" not in c:
        return c.get("state") == "SUCCESS"
    return c.get("status") == "COMPLETED" and c.get("conclusion") in PASSED_CONCLUSIONS


def _ci_problems(pr: dict) -> list:
    """Why CI is not green on the head: the merge state (CLEAN needs every required check) and any check whose
    newest run has not passed. A token that cannot read checks leaves only the merge state."""
    problems = [] if pr.get("mergeStateStatus") in ("CLEAN", "HAS_HOOKS") else [
        f"its merge state is {pr.get('mergeStateStatus')}"]
    rollup = pr.get("statusCheckRollup")
    if isinstance(rollup, list):
        bad = [c for c in latest_checks(rollup) if not _check_passed(c)]
        if bad:
            c = bad[0]
            problems.append(f"check {c.get('name') or c.get('context') or '?'} is "
                            f"{str(c.get('conclusion') or c.get('state') or c.get('status') or 'pending').lower()}"
                            + (f" (and {len(bad) - 1} more)" if len(bad) > 1 else ""))
    return problems


def _gate_pass(payload: dict, slug: str, branch: str, head: str, floor: str = "", found: dict = None) -> str:
    """"" when a gate PASS at a tier (at least `floor`) is recorded on branch at head: this session's newest record
    there, else a gate owner's (_remote_gate) named by the repo's overlay (monitoringOnly gateOwners); else why not.
    Simon's waiver (_waiver: an N/A quoting his words, e.g. his merge order) counts as a pass on this path, here or
    on a gate owner, while it is the newest record on the head across machines (by timestamp).
    `found` receives the PASS record's reason."""
    ok, gates = _session_gates(payload) if session_id(payload) != "unknown" else (False, [])
    mine = [x for x in gates if x[0] == branch and x[1] == head]
    if mine and mine[-1][2] == "PASS" and mine[-1][3] in TIER_RANK and TIER_RANK[mine[-1][3]] >= TIER_RANK.get(floor, 0):
        if found is not None:
            found["reason"] = mine[-1][4]
        return ""
    try:
        spec, _ = _monitoring_module().spec_for(slug)
    except Exception:
        spec = None
    owners = (spec or {}).get("gateOwners") or []
    if mine and _waiver(mine[-1]):
        # Simon's waiver (his merge order's words, intent-ledger.sh gate N/A ... [order <id>]) on this head: the
        # newest record across machines wins, so only a gate owner's record on this head stamped AFTER it holds the
        # merge; an older BLOCKED there never overrides it (2026-12-09: a remote worker's older BLOCKED refused a
        # merge Simon had ordered and waived). An unreadable owner ledger leaves the waiver standing.
        hc, stamp = _hc() if owners else "", mine[-1][5]
        for owner in owners if hc else []:
            records, _ = _owner_records(hc, owner, branch)
            newer = [r for r in records or [] if r[0] == branch and r[1] == head and r[5] > stamp]
            if newer and _vetoes(newer[-1]):
                return (f"{owner['machine']} recorded {newer[-1][2]} on {head[:12]} at {newer[-1][5]}, after "
                        f"Simon's waiver here at {stamp}")
        if found is not None:
            found["reason"] = mine[-1][4]
        return ""
    local = (f"the newest gate record from this session at {head[:12]} is {mine[-1][2]} {mine[-1][3] or '(no tier)'}"
             if mine else f"no gate record from this session is on {branch} at the full head {head[:12]}")
    if not owners:
        return local
    remote_ok, remote_cause = _remote_gate({"gateOwners": owners}, slug, branch, head, gates, floor, found,
                                           waiver_ok=True)
    return "" if remote_ok else local + (f"; the gate owner: {remote_cause}" if remote_cause else "")


PR_ORDER_FIELDS = "state,isDraft,mergeStateStatus,reviewDecision,labels,headRefOid,headRefName,baseRefName,url"


def order_at_head(number: str, order: dict, payload: dict, words: list, slug: str, where) -> tuple:
    """(verdict, cause) for carrying out Simon's standing order (standing_order) on the PR's current head.

    The order carries across new heads while every commit after it is this config's own (author or committer is
    the gh account Simon's sessions and remote workers commit as): a main merge, a conflict fix, a migration
    restamp, fix commits that meet his condition, a rebuild that drops parts. A commit by anyone else (another
    author or a bot) voids it, naming the commit; so does a later typed hold or cancel (standing_order).

    With no commit after the order an unconditional order passes as before. Otherwise, and for every conditional
    order, the bar decides: open, not a draft, no changes requested or hold label, the command pins the head
    (--match-head-commit), CI green on it (_ci_problems), and a gate PASS at a tier on it, this session's or a
    gateOwners machine's (_gate_pass). An order with conditions beyond the bar ("If it makes the interface
    consistent, and ...") also needs the gate reason to record each one met (conditions_unmet). An unconditional
    order whose later commits are only main merges and restamps leaving the PR's own diff unchanged passes with no
    new gate, as before (benign_move). None when the PR cannot be read: the caller keeps the older checks."""
    pr = _gh_json(["pr", "view", number, "--json", PR_ORDER_FIELDS + ",statusCheckRollup"], where, slug)
    if not isinstance(pr, dict):  # a token that cannot read checks fails the whole read (the Linux agent host)
        pr = _gh_json(["pr", "view", number, "--json", PR_ORDER_FIELDS], where, slug)
    got = re.search(r"/pull/(\d+)/?$", str((pr or {}).get("url", ""))) if isinstance(pr, dict) else None
    if not got or got.group(1) != number:
        return None, ""
    head, said = str(pr.get("headRefOid") or "").lower(), " ".join(str(order.get("quote") or "").split())[:80]
    if pr.get("state") != "OPEN":
        return False, f"#{number} is {str(pr.get('state') or 'unknown').lower()}"
    labels = [str(x.get("name", "")) for x in pr.get("labels") or [] if isinstance(x, dict)]
    if any(HOLD_LABEL_RE.search(x) for x in labels):
        return False, f"#{number} carries a hold label"
    conditions = order_conditions(order.get("quote") or "")
    conditional = bool(order.get("conditional") or conditions)
    hist = _after_order(number, pr, order)
    if "unread" in hist and not conditional:
        return None, hist["unread"]
    later = hist.get("later") or []
    if later:
        me = _own_login(where)
        if not me:
            return False, (f"your order (\"{said}\") stands, but the gh account could not be read to tell whose the "
                           f"commits after it are; rerun the same command")
        foreign = _foreign_commits(later, me)
        if foreign:
            c = foreign[-1]
            return False, (f"your order (\"{said}\") was for an earlier head of #{number}: commit "
                           f"{str(c.get('sha'))[:12]} by {_who(c)}, not this config's agents, came after it. Say "
                           f"'merge #{number}' again for the new changes")
        if not conditional and benign_move(hist)[0] is True:
            return True, ""
    elif not conditional:
        return True, ""
    problems = [why for bad, why in (
        (pr.get("isDraft"), "it is a draft"),
        (pr.get("reviewDecision") == "CHANGES_REQUESTED", "a review requests changes"),
        (pinned_head(words) != head, f"the command does not pin its head (--match-head-commit {head})")) if bad]
    problems += _ci_problems(pr)
    if not problems:
        hosted = re.search(r"github\.com/([^/]+/[^/]+)/pull/", str(pr.get("url", "")))
        found = {}
        gate = _gate_pass(payload, hosted.group(1) if hosted else slug, str(pr.get("headRefName") or ""), head,
                          found=found)
        problems += [gate] if gate else [x for x in [conditions_unmet(found.get("reason", ""), conditions)] if x]
    if problems:
        return False, (f"your order (\"{said}\") stands and is carried out once #{number} is at its bar on "
                       f"{head[:12]}: {'; '.join(problems)}")
    return True, ""


PARENT_REF_RE = re.compile(r"(?:#|/pull/)(\d+)\b")


def _aware(stamp: str):
    try:
        d = datetime.datetime.fromisoformat(str(stamp or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.astimezone()


def _parent_order(parent: str, window: list, where) -> dict:
    """Simon's order for a parent PR, merged or not: {quote, when, at, hold}, or {}. His explicit typed order first,
    else the ledger's pending, queued or executed decision (decision_ledger.parent_order), no model call."""
    times = getattr(window, "times", [])
    for i in range(len(window) - 1, -1, -1):
        sentence = explicit_order(window[i][0], parent)
        if sentence:
            return {"quote": sentence, "at": i, "when": times[i] if i < len(times) else "",
                    "hold": _held_after(parent, window, i)}
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
        import decision_ledger
        d = decision_ledger.parent_order(decision_ledger.root_of(where or os.getcwd()), parent, [t for t, _, _ in window])
    except Exception:
        d = None
    if not d:
        return {}
    quote = " ".join(str(d.get("quote") or "").lower().split())
    hits = [i for i, (t, _, _) in enumerate(window) if quote and quote in " ".join(t.lower().replace("’", "'").split())]
    if not hits:
        return {}
    return {"quote": d.get("quote", ""), "at": hits[-1], "when": str(d.get("ts") or ""),
            "hold": _held_after(parent, window, hits[-1])}


def inherited_order(number: str, window: list, payload: dict, words: list, slug: str, where) -> tuple:
    """(verdict, cause) for a follow-up PR this config's agents opened to finish a review finding on a PR Simon
    ordered merged (2026-12-08: #1971 finishing #1781's MEDIUM finding, "I already told you to not ask me again").
    It inherits the parent's order when ALL hold: its title or body cites the parent (#N or its link); he typed an
    order for the parent (merged or not) with no later hold or retraction on the parent or on this PR; this PR
    opened after that order; its author and every commit's author or committer is the gh account; and it is at its
    bar (open, not a draft, no changes requested or hold label, pinned head, CI green, a gate PASS at a tier on the
    head, each condition of the parent's order recorded met). (None, "") when it cites no ordered parent."""
    pr = _gh_json(["pr", "view", number, "--json", PR_ORDER_FIELDS + ",statusCheckRollup,author,title,body,createdAt"],
                  where, slug)
    if not isinstance(pr, dict):
        pr = _gh_json(["pr", "view", number, "--json", PR_ORDER_FIELDS + ",author,title,body,createdAt"], where, slug)
    got = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)/?$", str((pr or {}).get("url", ""))) if isinstance(pr, dict) else None
    if not got or got.group(2) != number:
        return None, ""
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    parent, order = "", {}
    for cited in dict.fromkeys(PARENT_REF_RE.findall(text)):
        if cited.lstrip("0") != number.lstrip("0"):
            order = _parent_order(cited.lstrip("0"), window, where)
            if order:
                parent = cited.lstrip("0")
                break
    if not order:
        return None, ""
    said = " ".join(str(order.get("quote") or "").split())[:80]
    if order.get("hold"):
        return False, f"#{number} follows up #{parent}, and {order['hold']}"
    for text_, asked, _ in window[order["at"] + 1:]:
        if holds(text_, number) and _hold_scope_covers(text_, asked, number) and PR_REF_RE.search(text_):
            return False, f"the user's later message (\"{' '.join(text_.split())[:80]}\") holds merging"
    head = str(pr.get("headRefOid") or "").lower()
    me = _own_login(where)
    if not me:
        return False, f"#{number} follows up #{parent}, but the gh account could not be read; rerun the same command"
    author = str((pr.get("author") or {}).get("login") or "").lower()
    if author != me:
        return None, ""  # another owner's follow-up inherits nothing: his word decides
    opened, given = _aware(pr.get("createdAt")), _aware(order.get("when"))
    if not opened or not given or opened < given:
        return None, ""  # not opened after the order: no follow-up of it
    rows = []
    for page in (1, 2, 3):
        got_rows = _gh_json(["api", f"repos/{got.group(1)}/pulls/{number}/commits?per_page=100&page={page}"], None, "")
        if not isinstance(got_rows, list):
            return False, f"#{number} follows up #{parent}, but its commits could not be read; rerun the same command"
        rows += [c for c in got_rows if isinstance(c, dict)]
        if len(got_rows) < 100:
            break
    foreign = _foreign_commits(rows, me)
    if foreign:
        c = foreign[-1]
        return False, (f"#{number} follows up #{parent}, but commit {str(c.get('sha'))[:12]} by {_who(c)}, not this "
                       f"config's agents, is on it. Say 'merge #{number}' for it")
    labels = [str(x.get("name", "")) for x in pr.get("labels") or [] if isinstance(x, dict)]
    problems = [why for bad, why in (
        (pr.get("state") != "OPEN", f"it is {str(pr.get('state') or 'unknown').lower()}"),
        (any(HOLD_LABEL_RE.search(x) for x in labels), "it carries a hold label"),
        (pr.get("isDraft"), "it is a draft"),
        (pr.get("reviewDecision") == "CHANGES_REQUESTED", "a review requests changes"),
        (pinned_head(words) != head, f"the command does not pin its head (--match-head-commit {head})")) if bad]
    problems += _ci_problems(pr)
    if not problems:
        found = {}
        gate = _gate_pass(payload, got.group(1), str(pr.get("headRefName") or ""), head, found=found)
        problems += [gate] if gate else [x for x in [conditions_unmet(found.get("reason", ""),
                                                                      order_conditions(order.get("quote")))] if x]
    if problems:
        return False, (f"your order for #{parent} (\"{said}\") carries to its follow-up #{number}, merged once it is "
                       f"at its bar on {head[:12]}: {'; '.join(problems)}")
    return True, ""


def pr_view(number: str, slug: str, where) -> dict:
    try:
        p = _run(["gh", "pr", "view", number, "--json", "number,title,headRefName,headRefOid,baseRefName,state,url,body,createdAt",
                  *(["--repo", slug] if slug else [])], cwd=where or None, capture_output=True, text=True,
                 timeout=min(6, time_left()))
        pr = json.loads(p.stdout) if p.returncode == 0 else {}
    except OutOfTime:
        raise
    except Exception:
        pr = {}
    got = re.search(r"/pull/(\d+)/?$", str(pr.get("url", ""))) if isinstance(pr, dict) else None
    return pr if got and got.group(1) == number else {}


HOLD_LABEL_RE = re.compile(r"\b(?:hold|on[- ]hold|do[- ]not[- ]merge|dnm|blocked|wip)\b", re.I)


def last_assistant_text(path: str) -> str:
    """The assistant's newest text in this session's transcript (the message the merge call belongs to)."""
    return _transcript_index().last_assistant_text(path, " ") if path else ""


def stated_merge(number: str, window: list, transcript: str, words: list, slug: str, where) -> tuple:
    """(allowed, cause) for a merge the session states instead of asking (Simon 2026-12-02: "just state which
    ones you're merging and merge them, so I just see the thing you're doing and intervene only if I want").
    Allowed when ALL hold: the session's newest message says "Merging #N"; Simon's newest typed message about
    #N is no hold; the PR is the current gh user's own, open, not a draft, mergeable CLEAN (required checks
    green), with no changes-requested review and no hold label; and the command pins its head sha. Another
    owner's PR or a teammate's hold still needs Simon's word. (False, "") when no merge was stated."""
    n = number.lstrip("0") or "0"
    if not re.search(rf"\bMerging\s+#0*{n}(?!\d)", last_assistant_text(transcript)):
        return False, ""
    for text, asked, _ in reversed(window):
        if holds(text, number) and _hold_scope_covers(text, asked, number):
            return False, f"the user's message (\"{' '.join(text.split())[:80]}\") holds merging"
        if orders(text, number, asked):
            break
    pr = _gh_json(["pr", "view", number, "--json",
                   "state,isDraft,mergeStateStatus,reviewDecision,labels,author,headRefOid,url"], where, slug) or {}
    me = (_gh_json(["api", "user"], where, "") or {}).get("login", "")
    got = re.search(r"/pull/(\d+)/?$", str(pr.get("url", "")))
    if not got or got.group(1) != number:
        return False, f"the stated merge of #{number} could not read the PR"
    author = str((pr.get("author") or {}).get("login", ""))
    if not me or author.lower() != me.lower():
        return False, f"#{number} is {author or 'another'}'s PR: a stated merge covers only the session's own PRs"
    labels = [str(lab.get("name", "")) for lab in pr.get("labels") or [] if isinstance(lab, dict)]
    problems = [why for bad, why in (
        (pr.get("state") != "OPEN", "it is not open"), (pr.get("isDraft"), "it is a draft"),
        (pr.get("mergeStateStatus") != "CLEAN", f"its merge state is {pr.get('mergeStateStatus')}, not CLEAN"),
        (pr.get("reviewDecision") == "CHANGES_REQUESTED", "a review requests changes"),
        (any(HOLD_LABEL_RE.search(x) for x in labels), "it carries a hold label"),
        (pinned_head(words) != str(pr.get("headRefOid") or "").lower(), "the command does not pin its head sha"),
        (not public_scan_passed(str(pr.get("url", "")), str(pr.get("headRefOid") or "")),
         "its public-repo scan has not passed on this head (run bin/public_repo_scan.py --repo <owner/name> "
         f"--pr {number})"))
        if bad]
    if problems:
        return False, f"the stated merge of #{number} is not at its bar: {'; '.join(problems)}"
    return True, ""


def _scan_module():
    """bin/public_repo_scan.py, or None when it cannot load (every caller then holds a listed repo)."""
    import importlib.util
    from pathlib import Path
    try:
        spec = importlib.util.spec_from_file_location(
            "public_repo_scan", Path(__file__).resolve().parent.parent / "bin" / "public_repo_scan.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except (OSError, ImportError, SyntaxError):
        return None


def public_scan_passed(url: str, head: str) -> bool:
    """True unless the PR is on one of Simon's public repos that merge with no ask (bin/public_repo_scan.py
    SCANNED_REPOS) and its head has no recorded passing scan: no work or personal name, path, host or account,
    images included, reaches a public repo through an unasked merge, and its tests passed on that head."""
    got = re.search(r"github\.com/([^/]+/[^/]+)/pull/", url)
    mod = _scan_module()
    if mod is None:
        return not got  # cannot load the scanner: a scanned repo stays held
    if not got or got.group(1) not in mod.SCANNED_REPOS:
        return True
    return mod.passed(got.group(1), head)


# Output trimming an agent appends to a merge ("... --squash 2>&1 | tail -3"): it changes what is printed, never what
# merges, and the outer lexer has already judged the executed command. Stripped before the one-plain-command check,
# because refusing it made the deny text ask Simon for a merge word his standing order already gives (2026-12-10:
# dark-night-herdr #10 refused twice for `2>&1 | tail -3`, then merged as a plain command).
OWN_REPO_OUTPUT_TAIL = re.compile(r"(?:\s+2>&1)?(?:\s*\|\s*(?:tail|head)(?:\s+-n)?(?:\s+-?\d+)?)?\s*\Z")


def own_repo_denial(number: str, cause: str) -> str:
    """The deny text for a PR on a listed own repo below its bar: the bar's cause and the fix, never a request for
    Simon's merge word, since his standing order already covers every listed repo (2026-12-10: "you shouldn't be
    asking me. You should just auto merge"). A typed hold is his word, so it names the hold and stops there."""
    if "holds merging" in cause:
        return f"Blocked `gh pr merge {number}`: {cause}. Wait for the user to lift the hold."
    return (f"Blocked `gh pr merge {number}`: {cause}. This repository merges at its bar under the user's standing "
            "order (bin/public_repo_scan.py SCANNED_REPOS): fix the cause and rerun one plain command; do not ask "
            f"the user to say 'merge #{number}'.")


def own_repo_merge(command: str, window: list, where) -> tuple:
    """(allowed, cause) for a PR on one of Simon's own personal tooling repos (bin/public_repo_scan.py
    SCANNED_REPOS), which merge at their bar with no per-PR word, like his config repairs (Simon, 2026-12-07:
    "herdr theme is always allowed to automerge like the config"). Allowed when ALL hold, each read fresh:
    the command is the one plain monitoring_shape form (one PR number, -R github.com/<owner/name>,
    --match-head-commit <40-hex sha>, at most --squash), the repo is listed, no message Simon typed holds
    #N, and the PR is the gh user's own, open, not a draft, mergeable CLEAN, with no changes-requested review or
    hold label, its head equal to the pinned sha, and that head's public-repo scan (its secret, identity and
    private-string checks plus the repo's own tests) recorded as passed. (False, "") for any other repo, so the
    other paths decide; a listed repo below its bar gets the named cause."""
    command = OWN_REPO_OUTPUT_TAIL.sub("", command)
    number, slug, pinned, why_not = monitoring_shape(command)
    mod = _scan_module()
    repo = slug
    if not repo:
        words = command.split()
        raw = merge_target(words)[2] if len(words) > 3 else ""
        repo = re.sub(r"^(?:https?://)?github\.com/", "", raw or "")
    if mod is None or repo not in mod.SCANNED_REPOS:
        return False, ""
    if why_not:
        return False, f"own-repo merges take one plain command: {why_not}"
    for text, asked, _ in reversed(window):
        if holds(text, number) and _hold_scope_covers(text, asked, number):
            return False, f"the user's message (\"{' '.join(text.split())[:80]}\") holds merging"
        if orders(text, number, asked):
            break
    pr = _gh_json(["pr", "view", number, "--json",
                   "state,isDraft,mergeStateStatus,reviewDecision,labels,author,headRefOid,url"], where, slug) or {}
    me = (_gh_json(["api", "user"], where, "") or {}).get("login", "")
    got = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)/?$", str(pr.get("url", "")))
    if not got or got.group(1) != slug or got.group(2) != number:
        return False, f"the own-repo merge of #{number} could not read the PR on {slug}"
    author = str((pr.get("author") or {}).get("login", ""))
    labels = [str(lab.get("name", "")) for lab in pr.get("labels") or [] if isinstance(lab, dict)]
    head = str(pr.get("headRefOid") or "").lower()
    problems = [why for bad, why in (
        (not me or author.lower() != me.lower(), f"it is {author or 'another'}'s PR, not the gh user's own"),
        (pr.get("state") != "OPEN", "it is not open"), (pr.get("isDraft"), "it is a draft"),
        (pr.get("mergeStateStatus") != "CLEAN", f"its merge state is {pr.get('mergeStateStatus')}, not CLEAN"),
        (pr.get("reviewDecision") == "CHANGES_REQUESTED", "a review requests changes"),
        (any(HOLD_LABEL_RE.search(x) for x in labels), "it carries a hold label"),
        (pinned != head, "the command does not pin its current head sha"),
        (not mod.passed(slug, head), "its public-repo scan (tests included) has not passed on this head (run "
                                     f"bin/public_repo_scan.py --repo {slug} --pr {number})"))
        if bad]
    if problems:
        return False, f"#{number} on {slug} is not at its bar: {'; '.join(problems)}"
    return True, ""


def pinned_head(words: list) -> str:
    found = [words[i + 1] for i, w in enumerate(words[:-1]) if w == "--match-head-commit"]
    found += [w.split("=", 1)[1] for w in words if w.startswith("--match-head-commit=")]
    return found[0].lower() if len(found) == 1 else ""


def gate_lead(payload: dict, words: list) -> str:
    """The gate cause for a pinned merge, read from this session's ledger before any network read or model step:
    "" when the newest record at the pinned head is a PASS at the branch's highest recorded tier, or Simon's
    waiver; else that cause (status, tier, head, record reason). 2026-12-10: for about 2 hours a merge of #2076
    was declined with "the merge check ran out of time" while the newest record at its head was BLOCKED standard,
    a cause readable locally in under 5 s; the user repeated himself."""
    head = pinned_head(words)
    if not FULL_SHA_RE.fullmatch(head) or session_id(payload) == "unknown":
        return ""
    ok, gates = _session_gates(payload)
    if not ok:
        return ""
    mine = [g for g in gates if g[1] == head]
    if not mine:
        return f"no gate record from this session is at the pinned head {head[:12]}"
    rec = mine[-1]
    if _waiver(rec):
        return ""
    ranks = [TIER_RANK[g[3]] for g in gates if g[0] == rec[0] and g[3] in TIER_RANK]
    top = max(ranks, default=-1)
    if rec[2] == "PASS" and rec[3] in TIER_RANK and TIER_RANK[rec[3]] >= top:
        return ""
    reason = " ".join(rec[4].split())
    cause = f"the newest gate record at {head[:12]} is {rec[2]} {rec[3] or '(no tier)'}"
    if rec[2] == "PASS":
        top_name = next(k for k, v in TIER_RANK.items() if v == top)
        cause += f", below the {top_name} tier recorded on {rec[0]}"
    return cause + (f" ({reason[:160]})" if reason else "")


def merge_denial(payload: dict, margs: list, where, scan: Scan) -> str:
    """The deny text for a merge, or "". The gate record's cause (gate_lead) is read first, from the local ledger,
    and leads every decline; a timeout or other cause may follow it, never replace it."""
    try:
        lead = gate_lead(payload, ["gh", "pr", "merge"] + [w.text for w in margs])
    except Exception:
        lead = ""
    why = _merge_denial(payload, margs, where, scan)
    if not why or not lead or "gate record" in why:  # no decline, nothing found, or the gate cause already says it
        return why
    m = re.match(r"Blocked `gh pr merge[^`]*`: ", why)
    if not m:
        return f"Blocked: {lead}. {why}"
    return f"{m.group(0)}{lead}; {why[m.end():]}"


def policy_checkout(where, slug):
    """Find the target's local journal without borrowing a same-number PR from cwd."""
    import decision_ledger
    mo = _monitoring_module()
    root = decision_ledger.root_of(where or os.getcwd())
    if mo.origin_slug(root).lower() == slug.lower():
        return root
    spec, error = mo.spec_for(slug)
    if not spec and not error:
        return None
    import obligations
    for ledger in obligations.registered():
        candidate = Path(ledger).parent.parent
        if mo.origin_slug(candidate).lower() == slug.lower():
            return candidate
    raise ValueError("target policy journal unavailable; run this merge from its repository checkout")


def policy_native_control(payload, root, slug, number, state, pr=None, cache=None):
    """Newest exact native finite instruction, independently of extractor success."""
    import human_record
    import decision_ledger
    import monitoring_only
    cache = {} if cache is None else cache
    sources = {(str(d.get('transcript') or ''), str(d.get('session') or '')) for d in state.values()}
    sources.add((str(payload.get('transcript_path') or ''), str(payload.get('session_id') or '')))
    controls = []
    for path, sid in sources:
        if not path or not sid:
            continue
        if (path,sid) not in cache:
            terminal = (os.environ.get('HC_TERMINAL_ID','') if path == str(payload.get('transcript_path') or '')
                        and sid == str(payload.get('session_id') or '') else '')
            cache[path,sid] = human_record.standing_events(path, sid, root, terminal)
        for event in cache[path,sid]:
            text = event['message']
            stamp = _aware(event.get('ts'))
            if not stamp:
                continue
            # Cursors and signed journal rows cannot hide a later native class veto.
            for row in decision_ledger.policy_rows(event):
                if row.get('action') != 'hold' and row.get('t') != 'standing-end':
                    continue
                if not human_record.verify_standing_event(event, root, allow_first=True):
                    continue
                scope = row.get('scope') or {}
                cancel_all = row.get('t')=='standing-end' and row['id']=='all standing orders'
                if row.get('t')=='standing-end' and not cancel_all:
                    target = state.get(row['id']) or {}
                    if target.get('action') not in ('merge','hold'):
                        continue
                    scope = target.get('scope') or {}
                if pr is None:
                    controls.append((stamp, False, event))
                    continue
                spec, error = monitoring_only.spec_for(slug)
                if error or not spec:
                    continue
                files, count = pr.get('files'), pr.get('changedFiles')
                if (not isinstance(files,list) or type(count) is not int or len(files)!=count or
                        not all(isinstance(f,dict) and isinstance(f.get('path'),str) for f in files)):
                    controls.append((stamp, False, event))
                    continue
                if cancel_all:
                    applies = not monitoring_only.classify(files, count, spec)
                else:
                    applies = any((scope.get('class') != 'sre-bot-fixes' or monitoring_only.path_matches(f['path'],spec))
                                  and (not scope.get('paths') or monitoring_only.matches_any(f['path'],scope['paths']))
                                  and not monitoring_only.matches_any(f['path'],scope.get('exclude',[])) for f in files)
                if applies:
                    controls.append((stamp, False, event))
            for clause in decision_ledger.directive_clauses(text):
                if decision_ledger.standing_clause(clause):
                    continue
                matched = {**event,'matched_clause':clause}
                vetoes = decision_ledger.numbered_vetoes({**event,'message':clause},root)
                if vetoes:
                    if (any(row['target']==number for row in vetoes)
                            and human_record.verify_standing_event(event,root,allow_first=True)):
                        controls.append((stamp,False,matched))
                    continue
                refs = re.findall(r'github\.com/([\w.-]+/[\w.-]+)/pull/\d+|([\w.-]+/[\w.-]+)#\d+|'
                                  r'(?:--repo|-R|\brepository|\brepo|\bin)\s+([\w.-]+/[\w.-]+)(?![\w./*-])',
                                  clause,re.I)
                if any(ref.lower().removesuffix('.git')!=slug.lower() for group in refs for ref in group if ref):
                    continue
                if (not PR_REF_RE.search(clause) or names_pr(clause,number)) and holds(clause,number):
                    if human_record.verify_standing_event(event,root,allow_first=True):
                        controls.append((stamp,False,matched))
                elif event.get('eligible_for_grant') and explicit_order(clause,number):
                    if human_record.verify_standing_event(event,root):
                        controls.append((stamp,True,matched))
    if controls:
        stamp,positive,event = max(controls,key=lambda row:(row[0],not row[1],str(row[2].get('event_id') or '')))
        return stamp,positive,{**event,'supersedes_veto':positive and any(not row[1] for row in controls)}
    return None


def class_owner_problems(payload, slug):
    """Respect another live source session; this session's own children may hand it a gated PR."""
    import worker_liveness
    import obligations
    import time
    from concurrent.futures import ThreadPoolExecutor
    result = worker_liveness.hc_json(['ls','--label','queue.role=source'], timeout=1)
    if not isinstance(result, dict) or not isinstance(result.get('terminals'), list):
        return {}, 'live source ownership could not be checked'
    terms = result['terminals']
    me = os.environ.get('HC_TERMINAL_ID', '')
    deadline = time.monotonic() + 2
    candidates = []
    terms = [t for t in terms if t.get('agent') in ('codex','claude-code')
             and t.get('state') not in ('finished','ended','dead','exited')]
    def metadata(term):
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            return None
        return worker_liveness.hc_json(['get', term['address']], timeout=remaining)
    with ThreadPoolExecutor(max_workers=4) as pool:
        details = list(pool.map(metadata, terms))
    for term, meta in zip(terms, details):
        if not isinstance(meta, dict):
            return {}, 'live source ownership metadata could not be read'
        term.update({k:meta[k] for k in ('parent','labels','name') if k in meta})
        origin = _monitoring_module().origin_slug(term.get('cwd') or '')
        if origin and origin.lower() != slug.lower():
            continue
        labels = term.get('labels') or {}
        number = str(labels.get('queue.pr') or '')
        if number.isdigit() and labels.get('queue.role') == 'source' and labels.get('queue.state') != 'superseded':
            target = str(labels.get('queue.repo') or origin).lower()
            if not target or target == slug.lower():
                candidates.append(term)
    mine = {me, *[t.get('address') for t in obligations._descendants(terms, me)]} if me else set()
    foreign = {}
    for term in candidates:
        if term['address'] not in mine:
            number = str(term['labels']['queue.pr'])
            foreign[number] = 'another live source session owns this PR: ' + term['address']
    return foreign, ''


def class_owner_problem(payload, number, slug):
    owners, error = class_owner_problems(payload, slug)
    return error or owners.get(number, '')


def class_merge_decision(payload, command, words, where, slug, number):
    """A class policy never enters the ordinary per-PR approval path.

    It can select only the registered monitoring-only class, whose complete existing
    bar still decides. Holds run before every alternate allowance.
    """
    if not slug:
        return None
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
    import decision_ledger
    root = policy_checkout(where, slug)
    if root is None:
        return None
    state = decision_ledger.policy_states(root, slug)
    native_cache = {}
    control = policy_native_control(payload, root, slug, number, state, cache=native_cache)
    if (not control or control[1] and not control[2].get("supersedes_veto")) and not any(d.get("kind") == "standing" and d.get("action") in ("merge", "hold")
                               or d.get('action') in ('hold','cancel') for d in state.values()):
        return None
    pr = monitoring_pr(number, slug)
    head = pinned_head(words)
    if (not pr or not FULL_SHA_RE.fullmatch(pr.get('headRefOid') or '') or
            str(pr.get("url", "")).lower() != f"https://github.com/{slug}/pull/{number}".lower()):
        return False, "the class policy needs a complete current PR read and its exact --match-head-commit"
    order = decision_ledger.class_order_for(root, number, pr, repo=slug, head=pr['headRefOid'], state=state)
    control = policy_native_control(payload, root, slug, number, state, pr=pr, cache=native_cache)
    if not order and (not control or control[1] and not control[2].get('supersedes_veto')):
        return None
    if head != pr['headRefOid']:
        return False, "the class policy needs its exact --match-head-commit"
    if order and order.get('reason') == 'source backfill incomplete':
        return False, 'native policy backfill is incomplete; finish capture before merging'
    policy_time = _aware((order or {}).get('ts'))
    if control and (not policy_time or control[0] >= policy_time):
        _, positive, event = control
        if not positive:
            return False, 'a later native instruction holds this PR'
        if _delegated(payload):
            return False, 'a delegated worker cannot merge'
        quote = event['matched_clause']
        override = dict(at=-1, quote=quote, head='', when=event['ts'],
                        conditional=bool(CONDITIONAL_RE.search(quote) or order_conditions(quote)))
        allowed, cause = order_at_head(number, override, payload, words, slug, root)
        # A condition which is unmet/unreadable is final; no monitoring fallback.
        return allowed is True, cause or 'the later explicit instruction has not met its conditions'
    if not order:
        return None
    if order.get("action") == "hold":
        return False, str(order.get("reason") or f"standing policy {order['id']} holds this PR")
    if _delegated(payload):
        return False, "a delegated worker cannot merge; the parent carries this standing policy"
    owner = class_owner_problem(payload, number, slug)
    if owner:
        return False, owner
    if not merge_target(words)[2]:
        _, _, _, why = monitoring_shape(command.strip())
        return False, why or "the monitoring-only merge needs an explicit --repo"
    scope = order.get("scope") or {}
    if scope.get("class") == "sre-bot-fixes":
        ok, cause, declared = monitoring_merge(payload, command, words, standing_sre=scope)
    else:
        ok, cause, declared = monitoring_merge(payload, command, words)
    if not declared and not ok:
        return False, "the target repository has no applicable monitoring-only declaration"
    return ok, cause or "the registered monitoring-only bar has not passed"


def guarded_rollback_hold(payload, where, slug, number, pr, record):
    """Read the owning session and current native vetoes for both sides of a rollback."""
    import guarded_rollback as gr
    import decision_ledger
    scope = gr.scope_of(record)
    original = str(scope.get("original_pr"))
    labels = pr.get("labels") if isinstance(pr, dict) else None
    if not isinstance(labels, list) or not all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in labels):
        return "the PR's hold labels could not be read"
    if any(HOLD_LABEL_RE.search(label["name"]) for label in labels):
        return "the PR carries a hold label"
    root = policy_checkout(where, slug)
    if root is None:
        return "the repository's policy checkout is unknown"
    state = decision_ledger.policy_states(root, slug)
    original_sources = [r for r in gr.signed_rows(gr.MERGES)
                        if r.get("session_id") == (scope.get("session_id") or record.get("session_id"))
                        and (str(r.get("pr")) == original or r.get("head") == scope.get("original_merge_sha")
                             or r.get("t") == "guarded-native-deploy")
                        and str(r.get("repo", "")).lower() == slug.lower()]
    sources = [payload] + [dict(transcript_path=r["transcript"], session_id=r["session_id"]) for r in original_sources]
    if any(not gr.native_path(str(source.get("transcript_path") or ""), str(source.get("session_id") or ""))
           for source in sources[1:]):
        return "the owning native hold history is unreadable"
    for source in sources:
        path, sid = str(source.get("transcript_path") or ""), str(source.get("session_id") or "")
        if path and gr.native_path(path, sid):
            import human_record
            try:
                codex = human_record._is_codex(path)
            except OSError:
                return "the owning native hold history is unreadable"
            if codex:
                try:
                    typed = human_record._codex_typed(path)
                except (OSError, ValueError):
                    return "the owning Codex hold history is unreadable"
                if not typed:
                    return "the owning Codex hold history is empty or incomplete"
                for target in (number, original):
                    for text in reversed(typed):
                        if explicit_order(text, target):
                            break
                        if holds(text, target) and _hold_scope_covers(text, set(), target):
                            return "a native Codex hold supersedes guarded rollback"
                continue
        for target in (number, original):
            control = policy_native_control(source, root, slug, target, state, pr=pr)
            if control and not control[1]:
                return "a native hold supersedes guarded rollback"
    return ""


def guarded_rollback_merge(payload, command, words, where, slug, number, receipt=None, outcome=None):
    """Standing rollback scope, proved by native ownership and signed home measurements.

    None means no applicable watch. False is a failed rollback bar, never a request for another
    merge word. This exception lets a watcher act without giving ordinary delegated work a merge.
    """
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
    import guarded_rollback as gr
    candidates = [receipt] if receipt is not None else [r for r in gr.signed_rows(gr.EVIDENCE)
        if r.get("t") == "data-broker-result" and str(gr.scope_of(r).get("repo") or "").lower() == slug.lower()]
    if not candidates:
        return None
    number_, repo, head, shape_error = monitoring_shape(command)
    if shape_error or number_ != number or repo.lower() != slug.lower():
        return None if receipt is None else (False, shape_error or "rollback command scope differs")
    pr = monitoring_pr(number, slug)
    branch = str(pr.get("headRefName") or "")
    match = re.fullmatch(r"guarded-revert/(\d+)-([0-9a-f]{12})", branch)
    if not match:
        return None if receipt is None else (False, "not the bound guarded revert branch")
    matching = [r for r in candidates if isinstance(r, dict)
                and str(gr.scope_of(r).get("repo") or "").lower() == slug.lower()
                and str(gr.scope_of(r).get("original_pr") or "") == match[1]
                and str(gr.scope_of(r).get("original_merge_sha") or "").startswith(match[2])]
    if not matching:
        return None if receipt is None else (False, "no matching signed watch evidence")
    record = next((r for r in reversed(matching) if gr.verified(r) and gr.action(r) == "revert"), None)
    if record is None:
        return False, "watch evidence is stale, incomplete, soft, shared, or still requires switch-off"
    gh = lambda args: _gh_json(args, where, "")
    if not gr.owned_merge(record, where, gh):
        return False, "the original PR has no proved native merge or production deploy by the owning session"
    scope = gr.scope_of(record)
    held = guarded_rollback_hold(payload, where, slug, number, pr, record)
    if held:
        return False, held
    if pinned_head(words) != pr.get("headRefOid") or head != pr.get("headRefOid"):
        return False, "the revert head moved after verification"
    not_ready = monitoring_not_ready(pr, [], monitoring_default_branch(slug))
    if not_ready:
        if outcome is not None:
            outcome["verification"] = True
        return False, not_ready
    # Read GitHub's actual required checks rather than borrowing a monitoring bot's path-specific jobs.
    checks = _run(["gh", "pr", "checks", number, "--repo", slug, "--required", "--json", "bucket,name,state"],
                  capture_output=True, text=True, timeout=min(8, time_left()), env=_gh_env())
    try:
        required = json.loads(checks.stdout) if checks.returncode in (0, 1, 8) else None
    except ValueError:
        required = None
    if not isinstance(required, list) or any(not isinstance(c, dict) or c.get("bucket") != "pass" for c in required):
        if outcome is not None:
            outcome["verification"] = True
        return False, "required CI is not confirmed green on the current head"
    me = _own_login(where)
    if not me or str((pr.get("author") or {}).get("login") or "").lower() != me.lower() or pr.get("isCrossRepository") is not False:
        return False, "the revert is not the session's same-repository PR"
    raw = gh(["api", f"repos/{slug}/pulls/{number}"])
    if any(HOLD_LABEL_RE.search(str(label.get("name") or "")) for label in raw.get("labels") or [] if isinstance(label, dict)):
        return False, "the revert carries a hold label"
    base = (raw.get("base") or {}).get("sha") if isinstance(raw, dict) else ""
    original = gh(["api", f"repos/{slug}/pulls/{scope['original_pr']}"])
    original_labels = original.get("labels") if isinstance(original, dict) else None
    if (not isinstance(original_labels, list)
            or not all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in original_labels)
            or any(HOLD_LABEL_RE.search(label["name"]) for label in original_labels)):
        return False, "the original PR's hold labels are held or unreadable"
    if not gr.complete_landed_delta(where, original) or not gr.exact_inverse(where, scope["original_merge_sha"], base, head):
        return False, "the revert is not the exact inverse of the original change on the current base"
    spec, error = _monitoring_module().spec_for(slug)
    if error:
        return False, error
    gate = all_owner_ship_gate_at_head(payload, spec or {}, slug, branch, head)
    if gate:
        if outcome is not None:
            outcome["verification"] = True
        return False, gate
    method = monitoring_merge_method(slug, str(pr.get("baseRefName") or ""), command)
    if method:
        return False, method
    return True, ""


def _merge_denial(payload: dict, margs: list, where, scan: Scan) -> str:
    texts = [w.text for w in margs]
    flags = {t.split("=", 1)[0] for t in texts}
    if "--disable-auto" in flags and not flags & MERGING_FLAGS:
        return ""  # turns auto-merge off and takes the PR out of the queue: the opposite of a merge
    words = ["gh", "pr", "merge"] + texts
    selector, number, repo = merge_target(words)
    if any(w.dyn for w in margs):
        return ("Blocked `gh pr merge`: the command carries a shell variable or substitution, so the PR it merges "
                "cannot be matched to the user's words. Run one `gh pr merge <bare number>` per PR; the user's "
                "words are not the problem, so do not ask him to resend them.")
    if not number:
        return (f"Blocked `gh pr merge`: `{selector}` is not a PR number." if selector else
                "Blocked `gh pr merge`: the command names no PR.") + " Run `gh pr merge <number>`."
    if scan.repo_env:
        return (f"Blocked `gh pr merge {number}`: the command sets GH_REPO or GH_HOST, which can point the merge at "
                "another repository. Name it with -R github.com/<owner>/<name> instead.")
    hosted = re.search(r"github\.com/([^/\s]+/[^/\s]+?)(?:/pull/\d+|\.git)?/?$", selector if "/pull/" in selector else repo)
    slug = hosted.group(1) if hosted else (repo if re.fullmatch(r"[\w.-]+/[\w.-]+", repo or "") else "")
    try:
        rollback = guarded_rollback_merge(payload, str((payload.get("tool_input") or {}).get("command", "")).strip(),
                                         words, where, slug or _monitoring_module().origin_slug(where), number)
        if rollback is not None:
            allowed, cause = rollback
            return "" if allowed else f"Blocked `gh pr merge {number}`: guarded rollback: {cause}."
    except (OutOfTime, subprocess.TimeoutExpired):
        return f"Blocked `gh pr merge {number}`: guarded rollback verification timed out."
    except Exception as exc:
        return f"Blocked `gh pr merge {number}`: guarded rollback verification failed ({type(exc).__name__})."
    try:
        class_result = class_merge_decision(payload, str((payload.get("tool_input") or {}).get("command", "")).strip(),
                                            words, where, slug or _monitoring_module().origin_slug(where), number)
    except (OutOfTime, subprocess.TimeoutExpired):
        return f"Blocked `gh pr merge {number}`: the standing class check timed out; its order stands."
    except Exception as exc:
        return f"Blocked `gh pr merge {number}`: the standing class check failed ({type(exc).__name__})."
    if class_result is not None:
        allowed, cause = class_result
        return "" if allowed else f"Blocked `gh pr merge {number}`: {cause}."
    # Simon's standing order decides FIRST, from the transcript and the ledger with no model call, before the
    # monitoring, bot and own-repo paths spend the hook's time budget (2026-12-08: #1350's logged order timed out
    # and fell through to the monitoring-only path). A timeout here never voids the order.
    msgs, order, order_said = [], {}, None
    if not _delegated(payload) and (where is not None or slug):
        try:
            msgs = finite_merge_messages(str(payload.get("transcript_path") or ""))
            slug = slug or _monitoring_module().origin_slug(where)
            order = standing_order(number, msgs, {}, where, "" if session_id(payload) == "unknown" else session_id(payload))
            if order.get("hold"):
                order_said = (False, order["hold"])
            elif order:
                order_said = order_at_head(number, order, payload, words, slug, where)
                if order_said[0] is True:
                    pin = _pin_problem(number, slug, where, words)
                    if not pin:
                        return ""
                    order_said = (False, pin.split(": ", 1)[-1].rstrip("."))
            else:  # a follow-up PR of an ordered parent inherits its order
                verdict, why = inherited_order(number, msgs, payload, words, slug, where)
                if verdict is True:
                    pin = _pin_problem(number, slug, where, words)
                    if not pin:
                        return ""
                    verdict, why = False, pin.split(": ", 1)[-1].rstrip(".")
                if verdict is False:
                    order = {"inherited": True, **({"hold": why} if "holds merging" in why else {})}
                    order_said = (False, why)
        except OutOfTime:
            return (f"Blocked `gh pr merge {number}`: checking the user's standing order ran out of time. The order "
                    "stands: rerun the same command once; do not ask him to repeat it.")
        except subprocess.TimeoutExpired:  # one slow read: the order stands, never voided by a timeout
            return (f"Blocked `gh pr merge {number}`: a GitHub read timed out while carrying out the user's standing "
                    "order. The order stands: rerun the same command once; do not ask him to repeat it.")
        except Exception as exc:
            order_said = (None, f"the standing-order check failed ({type(exc).__name__})")
    facts = {}
    try:
        ok, mcause, declared = monitoring_merge(payload, str((payload.get("tool_input") or {}).get("command", "")).strip(),
                                                words, facts=facts)
    except OutOfTime:
        ok, mcause, declared = False, "the monitoring-only checks ran out of time", True
    except Exception as exc:
        ok, mcause, declared = False, f"the monitoring-only checks hit malformed data ({type(exc).__name__})", True
    if ok:
        return ""
    mline = f"\nCause (monitoring-only merge): {mcause}." if declared and mcause else ""
    try:
        bot_ok, bot_cause, bot_declared = bot_fix_merge(payload, str((payload.get("tool_input") or {}).get(
            "command", "")).strip(), words)
    except OutOfTime:
        bot_ok, bot_cause, bot_declared = False, "the bot fix checks ran out of time", True
    except Exception as exc:
        bot_ok, bot_cause, bot_declared = False, f"the bot fix checks hit malformed data ({type(exc).__name__})", True
    if bot_ok:
        return ""
    if bot_declared and bot_cause:
        mline += f"\nCause (bot fix merge at its gate): {bot_cause}."
    try:
        own_ok, own_cause = own_repo_merge(str((payload.get("tool_input") or {}).get("command", "")).strip(),
                                           finite_merge_messages(str(payload.get("transcript_path") or "")), where)
    except OutOfTime:
        own_ok, own_cause = False, "the own-repo merge check ran out of time"
    except Exception as exc:
        own_ok, own_cause = False, f"the own-repo merge check failed ({type(exc).__name__})"
    if own_ok:
        return ""
    if own_cause:
        return own_repo_denial(number, own_cause)
    if _delegated(payload):
        return (f"Blocked `gh pr merge {number}`: a delegated worker reads a task brief, not the user's messages, "
                f"so it never merges. Hand #{number} back to the parent session: a remote worker sends it a queue "
                f"request with the gated head, and that session's guard carries the user's logged order.{mline}")
    if where is None and not slug:
        return (f"Blocked `gh pr merge {number}`: the directory it runs in is unknown (a cd the guard cannot "
                "follow). Name the repository with -R github.com/<owner>/<name>.")
    try:
        mo = _monitoring_module()
        slug = slug or mo.origin_slug(where)
        pin = _pin_problem(number, slug, where, words)
        if pin:
            return pin + mline
        # Every typed message counts, however old: a merge word stands until a later message holds it.
        try:
            info = pr_view(number, slug, where)
        except OutOfTime:
            info = {}
        allowed, cause = order_said if order_said else (None, "")
        if allowed is None:  # no order, or the PR could not be read: the older checks decide
            allowed, cause = logged_merge(number, msgs, info, where)
        if not allowed and not cause:
            allowed, cause = followup_merge(number, msgs, info, where, slug)
        if not allowed and not cause:
            allowed, cause = judged_merge(number, msgs, info)
        if not allowed and msgs and bare_merge_word(msgs[-1][0]) and not orders(msgs[-1][0], number, msgs[-1][1]):
            cause = bare_cause(msgs[-1][0])  # no stated merge follows a merge word that named no PR
        elif not allowed:
            stated, why = stated_merge(number, msgs, str(payload.get("transcript_path") or ""), words, slug, where)
            if stated or why:
                allowed, cause = stated, why or cause
    except OutOfTime:
        allowed, cause = False, "the merge check ran out of time"
    except Exception as exc:
        allowed, cause = False, f"the merge check failed ({type(exc).__name__})"
    if allowed:
        return ""
    # Print only the cause that decided (2026-12-10: denies listed monitoring and bot causes for PRs his order
    # governed). With his order, the order's bar decides; for a monitoring-only PR, its bar; otherwise his words,
    # with the monitoring line kept only when it names the file that put the PR outside the class.
    if order and not order.get("hold") and "Say 'merge #" not in cause:
        return (f"Blocked `gh pr merge {number}`: {cause}. The order stands: meet the bar and rerun; do not ask the "
                "user to repeat it.")
    if order:
        return f"Blocked `gh pr merge {number}`: {cause}. Say 'merge #{number}' to merge it."
    if facts.get("monitoring_only") and mline:
        return f"Blocked `gh pr merge {number}`: the monitoring-only bar is not met.{mline}"
    if not order:
        cause += (f". If the user typed his order in another session or on another machine, hand #{number} to that "
                  "session as a queue request; its guard carries the logged order")
    return f"Blocked `gh pr merge {number}`: {cause}. Say 'merge #{number}' to merge it.{mline}"


def _pin_problem(number: str, slug: str, where, words: list) -> str:
    """A repository with a bot class (or an unreadable overlay) merges only with the PR's head pinned: the deny
    text, or ""."""
    spec, error = _monitoring_module().spec_for(slug) if slug else (None, "")
    if not (spec or error):
        return ""
    if error:
        return f"Blocked `gh pr merge {number}`: {error}, so the merge declines."
    head = str(pr_view(number, slug, where).get("headRefOid") or "").lower()
    if not FULL_SHA_RE.fullmatch(head) or pinned_head(words) != head:
        return (f"Blocked `gh pr merge {number}`: merges in this repository pin the PR's head; add "
                f"--match-head-commit {head or '<full head sha>'} and rerun.")
    return ""


# ---------------------------------------------------------------- the hook

RISKY = False  # set once the payload is read: the crash and stall handlers deny only a possible merge or push


def deny(reason: str) -> int:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))
    return 0


CONFIG_PUSH_DENY = ("Blocked: push to the config repo's main: {}. A validated config repair lands with no question to "
                    "the user: run `/usr/bin/python3 ~/.agents/bin/config-land-check.py --root {} --diff`, read the "
                    "whole diff, then rerun with `--reviewed <diff-sha256>`.")


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return 0
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not QUICK_RE.search(plain(command)):
        return 0
    global RISKY
    RISKY = bool(OPAQUE_HIT_RE.search(plain(command)) or re.search(r"merge|push", plain(command), re.I))
    cwd = payload.get("cwd") or os.getcwd()
    scan = Scan(command, cwd)
    try:
        cmds = lex(command)
    except Unparsable:
        if OPAQUE_HIT_RE.search(plain(command)):
            return deny("Blocked: the command could not be parsed and names a merge or a default-branch push. "
                        "Rerun it as a plain command.")
        return 0
    for c in cmds:
        scan.judge(c.words, c)
    allow_main = os.environ.get("AGENT_ALLOW_MAIN_COMMIT") == "1"
    for action in scan.actions:
        if action[0] == "deny":
            return deny(f"Blocked: {action[1]}.")
        if action[0] == "push":
            _, args, where = action
            if where is None:  # after a cd the scan could not follow: judge the command, never the session's folder
                why = unknown_dir_push(args, payload, allow_main)
                if why:
                    return deny(why)
                continue
            if where and is_config_repo(where):
                problem = ("the push carries a shell variable" if any(a.dyn for a in args)
                           else config_push_problem(where, [a.text for a in args]))
                if problem and not allow_main:
                    return deny(CONFIG_PUSH_DENY.format(problem, where))
                continue
            why = push_denial(where or cwd, args, payload, allow_main)
            if why:
                return deny(why)
        if action[0] == "merge":
            why = merge_denial(payload, action[1], action[2], scan)
            if why:
                return deny(why)
            try:
                sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
                import guarded_rollback
                guarded_rollback.capture_before(payload)
            except Exception:
                pass  # Original authorization stands; missing transition proof declines only future rollback.
    return 0


# Under the 90 s hook timeout set in settings.json; the environment can only shorten it (the tests do).
WATCHDOG_MAX_S = 86.0


def _watchdog_limit() -> float:
    try:
        value = float(os.environ.get("GIT_COMMIT_GUARD_WATCHDOG_S") or WATCHDOG_MAX_S)
    except ValueError:
        return WATCHDOG_MAX_S
    return min(WATCHDOG_MAX_S, value) if value == value and value > 0 else WATCHDOG_MAX_S


WATCHDOG_S = _watchdog_limit()
STALL_DENY = json.dumps({"hookSpecificOutput": {
    "hookEventName": "PreToolUse", "permissionDecision": "deny",
    "permissionDecisionReason": "Blocked: the merge/push guard did not decide within its time limit, so it declines. "
                                "Rerun once; if it repeats, run the same command in the background (run_in_background) and read its "
                                "result, or retry it with the documented method flag. Do not hand the step to the user."}})


def _worker(data: str, w: int) -> None:
    """The decision itself, in a forked child: its output goes to the supervisor through the pipe."""
    import io
    sys.stdin, sys.stdout = io.StringIO(data), io.StringIO()
    try:
        stall = os.environ.get("GIT_COMMIT_GUARD_TEST_STALL")  # the tests' stand-in for a stalled read
        if stall and re.fullmatch(r"\d+(?:\.\d+)?", stall):
            time.sleep(float(stall))
        code = main()
    except Exception as exc:  # a crash exits non-zero, which the harness reads as allow
        code = deny(f"Blocked: the merge/push guard crashed ({type(exc).__name__}), so it declines. Rerun once; "
                    "if it repeats, run the same command in the background and read its result. Do not hand the step to the user.") if RISKY else 0
    out = sys.stdout.getvalue().encode()
    while out:
        out = out[os.write(w, out):]
    os._exit(code or 0)


def _supervise() -> int:
    """Runs the decision in a worker; one that has not finished by WATCHDOG_S, or dies without a word, is
    killed and a possible merge or push declines (a timed-out hook would let the command run)."""
    import select
    data = sys.stdin.read()
    risky = bool(re.search(r"gh|curl|git|merge|push", plain(data)))
    r, w = os.pipe()
    try:
        pid = os.fork()
    except OSError:
        os.close(r)
        os.close(w)
        if risky:
            print(STALL_DENY)
            return 0
        import io
        sys.stdin = io.StringIO(data)
        return main()
    if pid == 0:
        os.close(r)
        _worker(data, w)
    os.close(w)
    chunks, timed_out = [], False
    while True:
        left = HOOK_STARTED + WATCHDOG_S - time.monotonic()
        ready = select.select([r], [], [], max(0.0, left))[0] if left > 0 else []
        if not ready:
            timed_out = True
            break
        chunk = os.read(r, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    if timed_out:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    _, status = os.waitpid(pid, 0)
    if timed_out or os.WIFSIGNALED(status):
        if risky:
            print(STALL_DENY)
        return 0
    sys.stdout.write(b"".join(chunks).decode(errors="replace"))
    sys.stdout.flush()
    return os.WEXITSTATUS(status) if os.WIFEXITED(status) else 0


def explain(argv: list) -> int:
    """Read-only dry-run for one PR: every failing monitoring-only check, then the user's-words verdict over
    --transcript. Exit 0 when either path would merge it, 1 when neither would, 2 on bad input."""
    import argparse
    ap = argparse.ArgumentParser(prog="git-commit-guard.py --explain")
    ap.add_argument("--explain", action="store_true")
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--pr", required=True)
    ap.add_argument("--transcript", default="")
    ap.add_argument("--session", default="", help="session id (default: the transcript's file name)")
    ap.add_argument("--cwd", default=os.getcwd())
    ap.add_argument("--head", default="", help="full head sha to pin (default: the PR's head now)")
    a = ap.parse_args(argv)
    number, repo = a.pr.lstrip("#"), re.sub(r"^(?:https?://)?github\.com/", "", a.repo).strip("/")
    if not re.fullmatch(r"\d+", number) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        print("explain: --pr must be a number and --repo owner/name", file=sys.stderr)
        return 2
    global MONITORING_BUDGET_S, HOOK_STARTED
    MONITORING_BUDGET_S, HOOK_STARTED = 600.0, time.monotonic()
    head = (a.head or str(monitoring_pr(number, repo).get("headRefOid") or "")).lower()
    command = f"gh pr merge {number} -R github.com/{repo} --match-head-commit {head or '0' * 40} --squash"
    session = a.session or os.path.splitext(os.path.basename(a.transcript))[0] or "explain-dry-run"
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": session,
               "transcript_path": a.transcript, "cwd": a.cwd}
    collect = []
    try:
        ok, cause, declared = monitoring_merge(payload, command, command.split(), collect=collect)
    except Exception as exc:
        ok, declared, collect = False, True, collect + [f"raised {type(exc).__name__}: {exc}"]
    if not declared:
        collect.append("the repository declares no monitoring-only paths")
    print(f"monitoring-only dry-run (read-only): {repo}#{number} at {head[:12] or '(unreadable head)'}")
    print(f"verdict: {'MERGES AT THE BAR' if ok else 'DECLINES'}; failing checks: {len(collect)}")
    for cause in collect:
        print(f"- {cause}")
    try:
        bot_ok, bot_cause, bot_declared = bot_fix_merge(payload, command, command.split())
    except Exception as exc:
        bot_ok, bot_cause, bot_declared = False, f"raised {type(exc).__name__}: {exc}", True
    if bot_declared:
        print(f"bot fix at its gate: {'MERGES AT THE GATE' if bot_ok else 'DECLINES: ' + (bot_cause or 'not the bot PR')}")
    standing = False
    if a.transcript:
        msgs = finite_merge_messages(a.transcript)
        order = standing_order(number, msgs, {}, a.cwd)
        if order.get("hold"):
            print(f"standing order: HELD: {order['hold']}")
        elif order:
            verdict, why = order_at_head(number, order, payload, command.split(), repo, a.cwd)
            standing = verdict is True
            print(f"standing order (\"{' '.join(str(order.get('quote')).split())[:60]}\", head "
                  f"{str(order.get('head') or '?')[:12]}): "
                  f"{'MERGES' if standing else 'DECLINES: ' + (why or 'unreadable, older chain decides')}")
        else:
            print("standing order: none")
    words, why = judged_merge(number, finite_merge_messages(a.transcript)) if a.transcript else (False, "")
    if a.transcript:
        print(f"user's words: {'ALLOW' if words else 'DECLINE: ' + why}")
    return 0 if ok or bot_ok or words or standing else 1


if __name__ == "__main__":
    if "--explain" in sys.argv[1:]:
        sys.exit(explain(sys.argv[1:]))
    sys.exit(_supervise())
