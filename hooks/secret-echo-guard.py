#!/usr/bin/env python3
"""
Deny a Bash command whose NORMAL output is a credential value, when that output would land in the
transcript.

rules/security.md: "Never surface a secret VALUE into chat, context ... USING a secret is fine."
Prose alone did not hold: a review agent ran `stripe config --list`, which prints every profile's
live and test secret keys, and a key landed in the transcript. This guard enforces the rule where
the command word and subcommand decide the outcome. It does NOT block reading secret files
(rules/security.md: no file-read blockers); it blocks commands whose job is to echo a value.

WHAT IT DENIES (each entry verified against the tool's own help or docs; see the contract entry):
  stripe config --list | stripe listen --print-secret
  stripe listen (any run): prints "Your webhook signing secret is whsec_..." on start, so both
    stdout and stderr must go to a file; read that log redacted, never raw
  gh auth token | gh auth status --show-token/-t
  gcloud auth print-access-token / print-identity-token / application-default print-access-token
  aws configure export-credentials | aws configure get aws_secret_access_key / aws_session_token
  firebase login:ci
  security find-generic-password / find-internet-password with -w or -g | security dump-keychain -d
  op read | op item get --reveal
  bare env / printenv (the whole environment) | printenv <SECRET-LOOKING NAME>
  env piped to cat/sort/head... or to grep/awk/sed with a secret-looking pattern

WHAT IT ALLOWS (USING a value is fine; only an unconsumed print is denied):
  - the value redirected to a file or /dev/null, piped to a consumer (`| docker login ...`,
    `| pbcopy`, `| wc -c`), or captured by `$(...)` into an assignment or another command's argument;
  - help, status and list verbs (`stripe config --help`, `gh auth status`, `npm token list`, which
    prints abbreviated tokens only), and `env VAR=1 cmd`;
  - text that merely NAMES a command: a quoted string, a heredoc body, a grep pattern.

It parses the command (quotes, `$(...)`, backticks, pipelines, `sh -c`, `eval`, command prefixes)
instead of matching raw text, so awkward spacing, an absolute path, `&&` chains and `sh -c '...'`
are judged by what the shell would RUN. Fails OPEN on anything malformed or unparsed: a guard that
breaks the session gets switched off. hooks/process-kill-guard.py and hooks/capacity-timeout-guard.py
reuse parse, effective and shell_body (the latter also ECHOERS and FILTERS), so keep their signatures. No override variable: if the user wants a value printed they run
the command in their own terminal.

HAIKU STEP (bin/haiku_judge.py, kind secret-output): a hit in a HEURISTIC class (JUDGED below: process
command lines, a printenv of a secret-looking name) only MIGHT print a value, so the model is asked
whether this exact command's output can carry one; ok clears the keyword hit. A definite printer
(`gh auth token`, `stripe config --list`, ...) is never sent: its job is to print the value. No verdict
(timeout, error, CLAUDE_HAIKU_JUDGE=off) keeps the deny: this guard fails CLOSED on the judgement.

TWO READINGS: find_violation decides first. Only what it lets through gets the finer reading (`fine`: an environment beside harmless
columns, a list that a typed program or a `read` prints again, a command word that `$(which ps)` spells). So the finer one can add a
stop but never take one away. A text that neither can finish (an error, or nested too deep) is refused when it names a program of the list
(LISTED), and passes otherwise.
"""

import itertools
import json
import os
import re
import shlex
import sys
from pathlib import Path

# Hit classes whose output only MIGHT hold a credential: the Haiku step may clear them. Definite
# printers are absent on purpose.
JUDGED = ("pgrep -f with -l/-a", "ps with command arguments", "printenv ")

ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
REDIR_RE = re.compile(r"^(?P<fd>\d*|&)(?P<op>>>|>\||>&|>|<<<|<&|<)(?P<t>.*)$")
REDIR_OP_RE = re.compile(r"(\d*|&)(>>|>\||>&|>|<<<|<&|<)")
SECRETISH = re.compile(r"(?i)(key|token|secret|passw|credential|auth)")
DYN = "\x00"  # placeholder for a command substitution inside a word

SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
# Wrappers that run the next command; their own flags and numeric args are skipped.
WRAPPERS = {"sudo", "command", "builtin", "exec", "nohup", "time", "nice", "timeout", "xargs",
            "stdbuf", "if", "then", "else", "elif", "do", "while", "until", "!", "{"}
# Commands that print their stdin (or their arguments): a value piped into one is still printed.
PRINTERS = {"cat", "tee", "head", "tail", "less", "more", "cut", "tr", "sed", "awk", "gawk", "base64",
            "xxd", "od", "hexdump", "rev", "sort", "uniq", "fold", "fmt", "nl", "paste", "jq", "yq",
            "grep", "egrep", "fgrep", "rg", "echo", "printf", "column", "tac", "strings", "bat"}
# Commands that print their arguments: a value substituted into one is printed.
ECHOERS = {"echo", "printf", "print"}
PS_LONG = {"format", "pid", "ppid", "quick-pid", "sid", "tty", "user", "User", "group", "Group", "sort", "cols", "columns", "width", "rows", "lines"}
WHOLE = {"grep", "egrep", "fgrep", "rg", "head", "tail", "sort", "uniq", "tee", "cat"}  # stages that pass whole lines on
FILTERS = {"grep", "egrep", "fgrep", "rg", "awk", "gawk", "sed", "cut"}
STRIPE_SECRET_SAFE = 'export STRIPE_WEBHOOK_SECRET="$(stripe listen --print-secret 2>/dev/null)"'
STRIPE_LISTEN_SAFE = ('stripe listen --forward-to <url> >"$LOG" 2>&1 as a run_in_background call, then read the log redacted: '
                      'sed -E "s/whsec_[A-Za-z0-9]+/whsec_[redacted]/" "$LOG". Secret for the app: '
                      + STRIPE_SECRET_SAFE + ". Note --print-secret > /dev/null is not it: nothing is "
                      "captured")


class Cmd:
    def __init__(self):
        self.words = []    # list of (text, quoted)
        self.redirs = []   # list of (fd, op, target)
        self.op = ""       # operator after this command: | |& && || ; & \n
        self.substs = []   # parsed command substitutions: list of list[Cmd]
        self.shell_scripts = []  # parsed sh -c / eval bodies (filled by the analyser)

    def texts(self):
        return [w for w, _ in self.words]


def _match_paren(text, i):
    """Index of the ')' closing a '(' whose body starts at i. Quote-aware; len(text) if unclosed."""
    depth, q, n = 1, None, len(text)
    while i < n:
        c = text[i]
        if q:
            if c == "\\" and q == '"':
                i += 2
                continue
            if c == q:
                q = None
        elif c == "\\":
            i += 2
            continue
        elif c in "'\"":
            q = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def _match_backtick(text, i):
    n = len(text)
    while i < n:
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "`":
            return i
        i += 1
    return n


def parse(text):
    """Split a shell command into simple commands. Not a full shell grammar: enough to judge the
    command word, its arguments, pipelines, redirects, substitutions and nested `sh -c` scripts."""
    cmds, cur = [], Cmd()
    buf, inword, quoted = [], False, False
    heredocs = []
    i, n = 0, len(text)

    def end_word():
        nonlocal buf, inword, quoted
        if inword:
            cur.words.append(("".join(buf), quoted))
        buf, inword, quoted = [], False, False

    def end_cmd(op):
        nonlocal cur
        end_word()
        if cur.words or cur.substs:
            cur.op = op
            cmds.append(cur)
        elif cmds and op in ("|", "|&", "&&", "||"):
            cmds[-1].op = op
        cur = Cmd()

    def sub(inner):
        cur.substs.append(parse(inner))

    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c in "'\"" and inword and not quoted and REDIR_OP_RE.fullmatch("".join(buf)):
            end_word()  # >"$LOG": the operator stays an unquoted word, the quoted target follows
        if c in " \t":
            end_word()
        elif c == "\n":
            end_cmd("\n")
            for delim in heredocs:
                m = re.compile(rf"^[ \t]*{re.escape(delim)}[ \t]*$", re.M).search(text, i + 1)
                i = m.end() if m else n
            heredocs = []
        elif c == "\\":
            if nxt == "\n":
                i += 1
            elif nxt:
                buf.append(nxt)
                inword = quoted = True
                i += 1
        elif c == "'":
            j = text.find("'", i + 1)
            j = n if j == -1 else j
            buf.append(text[i + 1:j])
            inword = quoted = True
            i = j
        elif c == '"':
            inword = quoted = True
            i += 1
            while i < n and text[i] != '"':
                d = text[i]
                if d == "\\" and i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if d == "$" and text[i + 1:i + 2] == "(":
                    j = _match_paren(text, i + 2)
                    sub(text[i + 2:j])
                    buf.append(DYN)
                    i = j + 1
                    continue
                if d == "`":
                    j = _match_backtick(text, i + 1)
                    sub(text[i + 1:j])
                    buf.append(DYN)
                    i = j + 1
                    continue
                buf.append(d)
                i += 1
        elif c == "$" and nxt == "(":
            j = _match_paren(text, i + 2)
            sub(text[i + 2:j])
            buf.append(DYN)
            inword = True
            i = j
        elif c == "`":
            j = _match_backtick(text, i + 1)
            sub(text[i + 1:j])
            buf.append(DYN)
            inword = True
            i = j
        elif c == "(" and buf and "".join(buf) in ("<", ">") and not quoted:
            j = _match_paren(text, i + 1)  # process substitution <(...) / >(...)
            buf, inword = [], False
            sub(text[i + 1:j])
            buf.append(DYN)
            inword = True
            i = j
        elif c == "#" and not inword:
            j = text.find("\n", i)
            i = (n if j == -1 else j) - 1
        elif c == "<" and nxt == "<" and text[i + 2:i + 3] != "<":
            m = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z0-9_]+)\1").match(text, i)
            if m:
                heredocs.append(m.group(2))
                i = m.end() - 1
            else:
                buf.append(c)
                inword = True
        elif c == ";":
            end_cmd(";")
        elif c == "|":
            if nxt == "|":
                end_cmd("||")
                i += 1
            elif nxt == "&":
                end_cmd("|&")
                i += 1
            else:
                end_cmd("|")
        elif c == "&":
            if buf and buf[-1] in "<>":  # part of a redirect: >&2, 2>&1
                buf.append(c)
            elif nxt == ">":  # &>file
                buf.append(c)
                inword = True
            elif nxt == "&":
                end_cmd("&&")
                i += 1
            else:
                end_cmd("&")
        elif c in "()":
            end_cmd(";")
        else:
            buf.append(c)
            inword = True
        i += 1
    end_cmd("")
    for cmd in cmds:
        _split_redirects(cmd)
    return cmds


def _split_redirects(cmd):
    words, out, i = cmd.words, [], 0
    while i < len(words):
        text, quoted = words[i]
        m = None if quoted else REDIR_RE.match(text)
        if not m:
            out.append((text, quoted))
            i += 1
            continue
        target = m.group("t")
        if not target and i + 1 < len(words):
            target = words[i + 1][0]
            i += 1
        cmd.redirs.append((m.group("fd"), m.group("op"), target))
        i += 1
    cmd.words = out


def effective(words):
    """Strip env assignments and wrapper commands. Returns (words, env_bare).
    env_bare is True for a plain `env` that is left with nothing to run (it prints the environment)."""
    i, env_bare = 0, False
    while i < len(words):
        w = words[i]
        base = os.path.basename(w)
        if ASSIGN_RE.match(w):
            i += 1
        elif base == "env":
            i += 1
            start = i
            while i < len(words) and (words[i].startswith("-") or ASSIGN_RE.match(words[i])):
                i += 2 if words[i] in ("-u", "--unset") else 1
            env_bare = i >= len(words) and i == start
        elif base in WRAPPERS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or words[i].isdigit()
                                      or ASSIGN_RE.match(words[i])):
                i += 1
        else:
            break
    return words[i:], env_bare and i >= len(words)


def _positional(args):
    return [a for a in args if not a.startswith("-")]


def _flags(args):
    return [a for a in args if a.startswith("-")]


def _cluster_has(args, letters):
    """True when a single-dash flag cluster (-wa, -g) carries any of the letters."""
    return any(re.fullmatch(r"-[A-Za-z]+", a) and any(ch in a[1:] for ch in letters) for a in args)


def _ps_prints_arguments(args):
    """ps prints each process's full argument list (where a launcher key can sit) unless -c limits the
    command column to the executable name or every -o/-O list names only argument-free fields."""
    specs, adds, name_only, skip = [], False, False, False
    for i, a in enumerate(args):
        if skip:
            skip = False
            continue
        m = re.fullmatch(r"-([A-Za-z]*?)([oO])(.*)", a)
        if m:
            name_only = name_only or "c" in m.group(1)
            adds = adds or m.group(2) == "O"
            if m.group(3):
                specs.append(m.group(3))
            else:
                specs.append(args[i + 1] if i + 1 < len(args) else "")
                skip = True
        elif re.fullmatch(r"-[A-Za-z]+", a) and "c" in a[1:]:
            name_only = True
    if name_only:
        return False
    if adds or not specs:
        return True  # default columns end in the full command line
    fields = {f.split("=")[0].strip().lower() for spec in specs for f in re.split(r"[,\s]+", spec) if f}
    return bool(fields & {"command", "args", "cmd"})


def _ps_hides(args):
    """What _ps_prints_arguments misses: "the environment" (`e` without a dash, `-E` on a Mac, the environ column) or "command arguments"
    (a column list in another spelling: `args:200`, `%a`, `--format args`, `o args`), else "".
    Options: https://man7.org/linux/man-pages/man1/ps.1.html and ps(1) of macOS."""
    specs, value = [], False
    for a, after in zip(args, [*args[1:], ""]):
        if value and not a.startswith("-"):
            value = False
            continue
        value = False
        if a.startswith("--"):
            name, given, said = a[2:].partition("=")
            value = not given and name in PS_LONG
            specs += [said if given else after] * (name == "format")
            continue
        dash = a.startswith("-")
        letters = re.match(r"[A-Za-z]*", a[dash:])[0]
        before, listed, _ = re.split("([oO])", letters + "o", maxsplit=1)
        if ("E" if dash else "e") in re.split("[pUuGgtsq]" if dash else "[pUtqk]", before)[0]:
            return "the environment"
        if before != letters:
            rest = a[dash + len(before) + 1:]
            specs.append(rest or after)
            value = not rest
        else:
            value = letters[-1:] in tuple("pUuGgtsqC" if dash else "pUtqk")
    fields = {re.split("[=:]", f)[0].strip().lower() for spec in specs for f in re.split(r"[,\s]+", spec) if f}
    if "environ" in fields:
        return "the environment"
    return "command arguments" if fields & {"command", "args", "cmd"} or "%a" in "".join(specs) else ""


def classify(words, env_bare, fine=False):
    """Return (what, instead, stream, narrowing) when the command prints a credential, else None.
    stream is 'stdout', 'stderr' (security -g) or 'both' (stripe listen); narrowing marks env dumps, where a grep/cut that
    narrows the output to non-secret names counts as consumed."""
    if not words:
        if env_bare:
            return ("env", "printenv NAME >/dev/null && echo set (existence) or env | cut -d= -f1 (names)",
                    "stdout", True)
        return None
    cmd, args = os.path.basename(words[0]), words[1:]
    pos = _positional(args)
    if cmd == "stripe":
        if "config" in pos and "--list" in args:
            return ("stripe config --list",
                    "grep -E '^\\[|display_name|account_id' ~/.config/stripe/config.toml", "stdout", False)
        if "listen" in pos and "--print-secret" in args:
            return ("stripe listen --print-secret", STRIPE_SECRET_SAFE, "stdout", False)
        if "listen" in pos and not ({"-h", "--help"} & set(args)):
            # It prints the signing secret on start; which stream is not pinned, so hide both.
            return ("stripe listen with visible output", STRIPE_LISTEN_SAFE, "both", False)
    elif cmd == "gh":
        if pos[:2] == ["auth", "token"]:
            return ("gh auth token", "GH_TOKEN=$(gh auth token) your-command, or just run gh, which "
                    "authenticates itself", "stdout", False)
        if pos[:2] == ["auth", "status"] and ("--show-token" in args or _cluster_has(args, "t")):
            return ("gh auth status --show-token", "gh auth status (no token flag)", "stdout", False)
    elif cmd == "gcloud":
        if "auth" in pos:
            tail = pos[pos.index("auth") + 1:]
            if tail and tail[-1] in ("print-access-token", "print-identity-token"):
                return ("gcloud auth " + tail[-1], "TOKEN=$(gcloud auth " + tail[-1] +
                        ") your-command, or let gcloud authenticate itself", "stdout", False)
    elif cmd == "aws":
        if "configure" in pos:
            tail = pos[pos.index("configure") + 1:]
            if tail[:1] == ["export-credentials"]:
                return ("aws configure export-credentials",
                        "eval \"$(aws configure export-credentials --format env)\" (consumed, never "
                        "printed), or pass --profile to the aws command", "stdout", False)
            if tail[:1] == ["get"] and len(tail) > 1 and tail[1] in ("aws_secret_access_key",
                                                                       "aws_session_token"):
                return ("aws configure get " + tail[1],
                        "pass --profile to the aws command that needs it", "stdout", False)
    elif cmd == "firebase":
        if "login:ci" in pos:
            return ("firebase login:ci", "ask the user to run it in their own terminal, or use a service "
                    "account key via GOOGLE_APPLICATION_CREDENTIALS", "stdout", False)
    elif cmd == "security":
        if pos[:1] in (["find-generic-password"], ["find-internet-password"]):
            flags = _flags(args)
            if any(f.startswith("-") and not f.startswith("--") and "w" in f[1:] for f in flags):
                return ("security " + pos[0] + " -w",
                        "pass it to the consumer: security " + pos[0] + " -w ... | your-command",
                        "stdout", False)
            if any(f.startswith("-") and not f.startswith("--") and "g" in f[1:] for f in flags):
                return ("security " + pos[0] + " -g", "omit -g; without -w or -g only attributes print",
                        "stderr", False)
        if pos[:1] == ["dump-keychain"] and _cluster_has(args, "d"):
            return ("security dump-keychain -d", "security dump-keychain (no -d) lists items without secrets",
                    "stdout", False)
    elif cmd == "op":
        if pos[:1] == ["read"]:
            return ("op read", "op run -- your-command, or op read ... | your-command, or "
                    "op read --out-file <path>", "stdout", False)
        if pos[:2] == ["item", "get"] and "--reveal" in args:
            return ("op item get --reveal", "op item get without --reveal, or op run -- your-command",
                    "stdout", False)
    elif cmd == "pgrep":
        if _cluster_has(args, "f") and (_cluster_has(args, "la") or "--list-full" in args):
            return ("pgrep -f with -l/-a (full command lines)",
                    "pgrep -l <name> for names, pgrep -f <pattern> | xargs ps -o pid=,comm= -p (pid and executable, "
                    "no arguments), or pgrep -f <pattern> for PIDs only "
                    "(references/dev-server-hygiene.md § Private process inspection)", "stdout", False)
    elif cmd == "ps":
        shown = "command arguments" if _ps_prints_arguments(args) else fine and _ps_hides(args)
        if shown:
            return ("ps with " + shown,
                    "ps -p <pid> -o pid=,ppid=,pgid=,comm=, or pgrep -l <name> "
                    "(references/dev-server-hygiene.md § Private process inspection)", "stdout", False)
    elif cmd == "printenv":
        if not pos:
            return ("printenv", "printenv NAME >/dev/null && echo set (existence), or env | cut -d= -f1 (names)",
                    "stdout", True)
        if any(SECRETISH.search(p) for p in pos):
            return ("printenv " + " ".join(pos), "printenv NAME >/dev/null && echo set (existence)",
                    "stdout", False)
    return None


def _named(cmd):
    """effective(), with a command word that another command only names spelled out: `$(echo ps) aux`, `$(which ps) aux`."""
    words, env_bare = effective(cmd.texts())
    if not words or DYN not in words[0]:
        return words, env_bare
    at = sum(w.count(DYN) for w in cmd.texts()) - sum(w.count(DYN) for w in words)
    inner = cmd.substs[at] if at < len(cmd.substs) else []  # none: the text of a `bash -c` whose own substitution is read elsewhere
    said = inner[0].texts() if inner else []
    if said[:2] == ["command", "-v"]:
        said = said[1:]
    elif not said or os.path.basename(said[0]) not in ECHOERS | {"which", "type", "whence"}:
        return words, env_bare
    name = " ".join(itertools.dropwhile(lambda w: w[:1] in ("-", "%"), said[1:]))
    return effective(words[0].replace(DYN, name, 1).split() + words[1:])


def _redirect_hides(cmd, stream):
    """True when the command's own redirects keep the stream out of the transcript."""
    visible = ("/dev/stdout", "/dev/stderr", "/dev/tty")
    merged = any(fd == "2" and op == ">&" and t == "1" for fd, op, t in cmd.redirs)
    if stream == "stderr" and not merged:
        return any(t not in visible and ((fd == "2" and op in (">", ">>", ">|"))
                                         or (fd == "&" and op in (">", ">>"))   # &>file
                                         or (fd == "" and op == ">&" and not t.isdigit()))  # >&file
                   for fd, op, t in cmd.redirs)
    for fd, op, t in cmd.redirs:
        if fd in ("", "1", "&") and op in (">", ">>", ">|") and t not in visible:
            return True
        if fd in ("", "1") and op == ">&" and not t.isdigit() and t not in visible:
            return True
    return False


def _pipe_continues(nxt_cmd, narrowing):
    """Does the next stage of a pipeline pass the value through to the transcript?"""
    words, _ = effective(nxt_cmd.texts())
    if not words:
        return False
    base, args = os.path.basename(words[0]), words[1:]
    if base in ("grep", "egrep", "fgrep", "rg") and (_cluster_has(args, "qcl") or "--quiet" in args
                                                       or "--count" in args):
        return False
    if narrowing and base in FILTERS:
        if base == "cut":
            return "-f1" not in args and not ("-f" in args and "1" in args)
        return any(SECRETISH.search(a) for a in args)
    return base in PRINTERS


def _typed_program(cmd):
    """A small program typed in place: `python3 -c`, `perl -ne`, `node -e`. What it prints is not read here, so it counts as all."""
    words, _ = _named(cmd)
    return bool(words) and bool(re.fullmatch(r"python[\d.]*|perl|ruby|node", os.path.basename(words[0]))) and any(
        re.fullmatch(r"-\w*[cep]|--eval|--print", a) for a in itertools.takewhile(lambda a: a.startswith("-"), words[1:]))


def _loop_prints(cmds, j):
    """Does a `read` at cmds[j] (a `while` loop, or a block in braces) print the last name it fills, which holds the rest of the line?"""
    words, _ = effective(cmds[j].texts())
    if words[:1] != ["read"]:
        return False
    name = ([w for w in words[1:] if re.fullmatch(r"[A-Za-z_]\w*", w)] or ["REPLY"])[-1]
    end = next((k for k in range(j + 1, len(cmds)) if cmds[k].texts()[:1] in (["done"], ["}"])), len(cmds))
    if end < len(cmds) and not echoed(cmds, end, "stdout", False, True):
        return False
    shown = re.compile(r"\$(?:%s\b|\{%s[}\[:])" % (name, name))
    return any(os.path.basename((effective(cmds[k].texts())[0] or [""])[0]) in ECHOERS | PRINTERS and echoed(cmds, k, "stdout", False, True)
               and any(shown.search(w) for w in cmds[k].texts() + [target for _, _, target in cmds[k].redirs]) for k in range(j + 1, end))


def _names_only(cmd):
    """`grep -oE '^NAME='` behind an environment, one variable a line: it prints names."""
    words = cmd.texts()
    return words[:1] == ["grep"] and _cluster_has(words[1:], "o") and bool(re.fullmatch(r"\^[\w()|\[\]?*+-]*=", words[-1]))


def echoed(cmds, idx, stream, narrowing, parent_echoed, fine=False):
    """Does the output of cmds[idx] reach the transcript? FINE: it is a process list, which nobody needs to hand to a program, so one
    that a typed program or a `read` prints again counts too, as long as every stage before passed whole lines on."""
    if not parent_echoed:
        return False
    if stream == "both":
        return (echoed(cmds, idx, "stdout", narrowing, parent_echoed)
                or echoed(cmds, idx, "stderr", narrowing, parent_echoed))
    first = cmds[idx]
    merged = any(fd == "2" and op == ">&" and t == "1" for fd, op, t in first.redirs)
    if stream == "stderr" and not merged:
        return not _redirect_hides(first, "stderr")  # a pipe carries stdout only
    j, whole = idx, fine
    while True:
        cmd = cmds[j]
        if _redirect_hides(cmd, stream if j == idx else "stdout"):
            return False
        if cmd.op in ("|", "|&") and j + 1 < len(cmds):
            if fine and _names_only(cmds[j + 1]):
                return False
            if not _pipe_continues(cmds[j + 1], narrowing) and not (whole and _typed_program(cmds[j + 1])):
                return whole and _loop_prints(cmds, j + 1)
            j += 1
            whole = whole and os.path.basename((_named(cmds[j])[0] or [""])[0]) in WHOLE
            continue
        return True


def shell_body(words):
    """The script text of `sh -c '...'` / `bash -lc '...'` / `eval ...`, else None."""
    if not words:
        return None
    base, args = os.path.basename(words[0]), words[1:]
    if base == "eval":
        return " ".join(args)
    if base in SHELLS:
        for k, a in enumerate(args):
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a):
                rest = [x for x in args[k + 1:] if not x.startswith("-")]
                return rest[0] if rest else None
    return None


def find_violation(cmds, parent_echoed=True, depth=0, fine=False, listed=True):
    """FINE is the finer reading; LISTED then says whether a process list printed here would be seen (echoed)."""
    if depth > 6:
        raise RecursionError
    for idx, cmd in enumerate(cmds):
        words, env_bare = _named(cmd) if fine else effective(cmd.texts())
        hit = classify(words, env_bare, fine)
        listing = fine and bool(hit) and hit[0].startswith(("pgrep -f", "ps with"))
        if hit and echoed(cmds, idx, hit[2], hit[3], listed if listing else parent_echoed, listing):
            return hit
        cmd_echoed = echoed(cmds, idx, "stdout", False, parent_echoed)
        cmd_listed = fine and echoed(cmds, idx, "stdout", False, listed, True)
        body = shell_body(words)
        if body:
            found = find_violation(parse(body), cmd_echoed, depth + 1, fine, cmd_listed)
            if found:
                return found
        printed = bool(words) and os.path.basename(words[0]) in ECHOERS
        for inner in cmd.substs:
            found = find_violation(inner, printed and cmd_echoed, depth + 1, fine, printed and cmd_listed)
            if found:
                return found
    return None


PAT = r"""(?P<pat>'[^'\n]*'|"[^"$`\\\n]*"|[^\s|;&<>$`'"()]+)"""
FIND = (r"(?P<find>pgrep\s+-(?:fl|lf|fa|af)\s+" + PAT
        + r"|ps\s+(?=-|aux)-?(?P<form>aux|ef|axww)w*\s*\|\s*grep\s+(?P<options>-[iF]+\s+)?" + PAT.replace("<pat>", "<pat2>") + r"(?:\s*\|\s*grep\s+-v\s+grep)?)")
FULL = re.compile(r"^\s*" + FIND + r"\s*$")
STEP = re.compile(r"(?:^|&&|\|\||[;(\n])\s*" + FIND + r"(?=\s*(?:$|[;|&)\n]))")
MOST_PATTERN = 200  # letters; the checks of a pattern grow steeply with its length, and past the hook's time everything passes
# It ends as `pgrep` ends: 1 without a match, so `&& echo up || echo down` behind it stays true.
SAFE_LIST = '(ids=$(pgrep {flags} {pat}) && ps -o {columns} -p "$(echo "$ids" | paste -sd, -)")'
MARK = "\x01"  # stands for a list while the steps behind it are read
GROUP_ENDS = re.compile(r"(?:\)|[;&\n]\s*(?:\}|done|fi|esac))\s*\d?(?:>|\|(?!\|))")  # a group whose output goes on into a pipe or a file
KEEP_ALL = {"head", "tail", "cut", "sort", "uniq", "wc", "cat", "column", "nl", "kill", "ps"}  # steps that choose no line by its text
LISTED = re.compile(r"\b(?:stripe|gh|gcloud|aws|firebase|security|op|pgrep|ps|printenv|env)\b")
# Every column stays where the typed command has it, so a later `awk '{print $2}'` still reads the process's own number: only the arguments
# become the short program name and the start time becomes the age. `ucomm`, as `comm` on a Mac can be a title the process gave itself.
COLUMNS = {"aux": "user=,pid=,pcpu=,pmem=,vsz=,rss=,tt=,stat=,etime=,time=,ucomm=", "ef": "user=,pid=,ppid=,pcpu=,etime=,tt=,time=,ucomm=",
           "axww": "pid=,tt=,time=,ucomm=", None: "pid=,ucomm=,ppid=,etime="}
PLAIN = re.compile(r"(?:[\w /:@=,.-]|\\\.|\[\w\]|(?<!^)\|(?!$))+", re.A)  # a pattern that means the same to grep and to pgrep
ALL = re.compile(r"-auxw*|-[AaefhjlmrvwxX]*o?|[aefhjlmruvwxX]+")  # options of ps that pick no process by its id, user or terminal
KEYLIKE = re.compile(r"(?=[\w+/-]*\d)(?=[\w+/-]*[A-Za-z])[\w+/-]{20,}|\b(?:[spr]k|gh[a-z]|whsec|xox[a-z])[_-]|\bAKIA")


def _private(m):
    """The private list for one search that FIND read. grep's "or" is `\\|`, that of pgrep `|`."""
    return SAFE_LIST.format(flags="-if" if "i" in (m["options"] or "") else "-f", pat=m["pat"] or m["pat2"].replace("\\|", "|"), columns=COLUMNS[m["form"]])


def _by_text(cmds, k):
    """Does a step behind the list at cmds[k] choose by the text of its lines, or write them where a later one can?"""
    while True:
        if any(target not in ("/dev/null", "1", "2") for _, _, target in cmds[k].redirs):
            return True
        if cmds[k].op not in ("|", "|&"):
            return False
        k += 1
        words, _ = effective(cmds[k].texts()) if k < len(cmds) else ([], False)
        base = os.path.basename(words[0]) if words else ""
        if not (base in KEEP_ALL or words == ["grep", "-v", "grep"]
                or base == "awk" and len(words) == 2 and re.fullmatch(r"\s*\{\s*(?:print|system)\b[^/~<>={}]*\}\s*", words[1])):
            return True


def safe_process_listing(command):
    """The private form of the two process searches agents reach for first. `pgrep -fl X` and `ps aux | grep X` print every match's full
    argument list (where tokens live); the rewrite keeps the same full-command match through `pgrep -f` and prints the same columns with
    the short program name for the arguments. None: no search read here (inside quotes, beside a heredoc, an unusual form), the deny
    stands. "": one was read, but its list would change what the command does, since a later step looks for a text (`grep -v keep`) that
    the list no longer holds, or its pattern is too long: refused for certain."""
    m = FULL.match(command)
    if m:
        return _private(m) if len(m["pat"] or m["pat2"]) <= MOST_PATTERN else ""
    # As one step of a longer command: each search that starts a step outside quotes gets the same private form.
    if "<<" in command:  # the match could sit in text that is only written
        return None
    out, marked, at = [], [], 0
    for m in STEP.finditer(command):
        if any(len(re.findall(r"(?<!\\)" + q, command[:m.start("find")])) % 2 for q in ("'", '"')):
            continue
        if len(m["pat"] or m["pat2"]) > MOST_PATTERN:
            return ""
        before = command[at:m.start("find")]
        out += [before, " " * before.endswith("(") + _private(m)]  # `((` would be arithmetic
        marked += [before, MARK]
        at = m.end("find")
    if not out:
        return None
    text = "".join(marked) + command[at:]
    cmds = parse(text)
    lists = [k for k, cmd in enumerate(cmds) if cmd.texts() == [MARK]]  # fewer than were read: one sits in a `$(...)`, for a later step
    if 2 * len(lists) != len(out) or "() {" in text or GROUP_ENDS.search(text.split(MARK, 1)[1]) or any(_by_text(cmds, k) for k in lists):
        return ""
    new = "".join(out) + command[at:]
    return None if find_violation(parse(new)) else new


def _own_list(cmds, idx, command):
    """The private list for the search at cmds[idx], or None. The list is written here: of the typed command only the pattern goes in,
    quoted, and only when it is plain, no key and stands in the text as the shell passes it on."""
    words = cmds[idx].texts()
    if os.path.basename(words[0]) == "ps":  # of all processes, into one plain grep
        said = [w for k, w in enumerate(words[1:]) if not (k and words[k].endswith("o"))]
        if (not all(map(ALL.fullmatch, said)) or cmds[idx].op != "|" or idx + 1 >= len(cmds) or not cmds[idx + 1].words
                or not any("A" in w or "e" in w and w[0] == "-" or {"a", "x"} <= set(w) for w in said)):
            return None
        words = cmds[idx + 1].texts()
    base, options = os.path.basename(words[0]), words[1:-1]
    flags = "".join(w[1:] for w in options)
    if (len(words) < 2 or any(w[:1] != "-" for w in options) or base not in ("grep", "egrep", "pgrep")
            or not set(flags) <= set("fail" if base == "pgrep" else "Ei")):
        return None
    pat = typed = words[-1]
    if base == "grep" and "E" not in flags:  # its "or" is `\|`, that of pgrep `|`
        pat = pat.replace("\\|", "|")
        typed = pat.replace("|", "\\|")
    if len(pat) > MOST_PATTERN or pat[:1] == "-" or not PLAIN.fullmatch(pat) or typed not in command or SECRETISH.search(pat) or KEYLIKE.search(pat):
        return None
    return SAFE_LIST.format(flags="-if" if "i" in flags else "-f", pat=shlex.quote(pat), columns="pid=,ppid=,etime=,ucomm=")


def ready_list(command):
    """The private list for the first search in COMMAND that prints arguments, for the reason of the refusal, else ""."""
    cmds = parse(command)
    for idx, cmd in enumerate(cmds):
        if cmd.words and (classify(*effective(cmd.texts())) or ("",))[0].startswith(("pgrep -f", "ps with")):
            found = _own_list(cmds, idx, command)
            if found:
                return found
    return ""


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if payload.get("tool_name") != "Bash":
            return 0
        command = payload.get("tool_input", {}).get("command", "")
        if not isinstance(command, str) or not command.strip():
            return 0
    except Exception:
        return 0  # no command to read
    try:
        cmds = parse(command)
        hit = find_violation(cmds) or find_violation(cmds, fine=True)
    except Exception:
        # `g\h` and `g''h` start gh too: the text as typed, then without what a shell drops from a name
        named = LISTED.search(command) or LISTED.search(re.sub(r"\\\n|[\\'\"]", "", command))
        hit = named and (f"{named[0]}, in a text too deep or too broken to read,", "each step in a call of its own", "", False)
    if not hit:
        return 0
    what, instead, _stream, _narrowing = hit
    judged, safe, ready = what.startswith(JUDGED), None, ""
    if what.startswith(("pgrep -f", "ps with")):
        try:
            safe = safe_process_listing(command)
            if safe == "" or safe and find_violation(parse(safe), fine=True):
                judged, safe = False, None  # the list would not do, or another part still prints: refused, and nobody lets the typed one run
            ready = "" if safe else ready_list(command)
        except Exception:
            judged, safe = False, None
        if ready:
            instead = ready + ("\n(as it stands, in a call of its own: id, parent, age and short program name of what matches this pattern; "
                               "a later step of yours, `grep -v` too, is not in it)")
    if safe:
        # rewrite in place instead of denying: 127 of these denials in four weeks each cost a turn. No
        # permissionDecision, so the normal permission flow still decides the rewritten call
        # (https://code.claude.com/docs/en/hooks, PreToolUse decision control).
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": {**payload.get("tool_input", {}), "command": safe},
            "additionalContext": (f"secret-echo-guard rewrote `{command.strip()[:120]}` to `{safe}`: `pgrep -f` searches "
                                  "the pattern, and the columns stand where they stood, with the short program name for the arguments and the age for the start "
                                  "time. A later step sees names, never arguments (rules/security.md)."),
        }}))
        return 0
    second = ""
    if judged:
        verdict = _judge(command, what)
        if verdict.get("ok") is True:
            return 0  # the model read this exact command as unable to print a value
        if verdict.get("reason"):
            second = f"\nHaiku check: {verdict['reason']}"
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"Blocked: `{what}` can print a credential value into the transcript. rules/security.md: "
                "never surface a secret VALUE into chat or context.\n"
                f"Run instead: {instead}\n"
                "Using a credential stays allowed (redirect it to a file, pipe it to the consumer, or "
                "capture it with $(...) into the command that needs it). If the user wants the value "
                "shown, ask them to run the command in their own terminal." + second
            ),
        }
    }))
    return 0


def _judge(command, what):
    """The shared Haiku step's verdict for a heuristic hit; {} on any failure (the deny stands)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
        import haiku_judge
        return haiku_judge.judge("secret-output", {"command": command[:2000], "rule": what})
    except Exception:
        return {}


if __name__ == "__main__":
    sys.exit(main())
