#!/usr/bin/env python3
"""
Deny starting a headless claude or codex session that would be counted as one of Simon's sessions.

A `claude -p` or `codex exec` child runs every hook. Started through bin/claude-launch.py or
bin/codex-launch.py (the `claude` and `codex` shell functions) it carries AGENT_DELEGATED_WORKER=1,
so the hooks record it as a worker. Started any other way it is indistinguishable from a session
Simon typed in: it writes ledger records and a plan, counts as unlearned, and the reaper keeps
everything it touched forever. On 2026-11-28 a regression-matrix script spawned 70 such probes.

WHAT IT BLOCKS, unless AGENT_DELEGATED_WORKER appears in the command or the script:
  - a typed command that reaches the binary, not the shell function: `timeout 60 claude -p`,
    `env X=1 claude -p`, `command claude -p`, `/path/to/claude -p`, `xargs claude -p`, and the same
    forms of `codex exec`;
  - a script the command runs (python3 x.py, bash x.sh, node x.mjs, ./x) whose text spawns
    `claude -p` / `--print` or `codex exec`, in shell or in an argv list.
A plain `claude -p ...` at the start of a command passes: it is the launcher function.
It also denies `hc run` of a role agent (a role in contracts/agent_roles.json with a space: --name or a
`role=` label naming it, a template named for it, or a brief naming its skill): hc run parents the agent to
the caller, so it shows as a child row and dies with it. bin/agent_roles.py start|send is the one way.
It also denies a parentless agent launch: `herdr-app do space.new|tab.new` whose argv starts claude or
codex, and `hc run --no-parent` of one. Both give the terminal `parent: null`, so Herdr's Agents sidebar
shows it as a top-level row instead of under the agent that launched it (2026-12-11: the asus machine
verify started with space.new sat under Working, then Done). bin/worker_launch.py is the launch path;
HERDR_TOP_LEVEL=simon-asked in the command lets through a space Simon asked to work in himself.
It also denies piping or redirecting into `hc exec` without `-i`/`--stdin`: hc exec feeds the program an empty
stdin unless told, so `base64 f | hc exec --on box -- sh -c 'base64 -d > f'` writes an empty file and exits 0
(2026-12-11, a file staged on a remote box came out empty). Use `-i`, or `hc file write --on <machine> <abs path>`.
Scripts under this config's own bin/ and hooks/ pass: each sets the marker, runs with hooks off, or only names the words.
Fails OPEN on anything malformed: a guard that breaks the session gets switched off.
"""

import json
import os
import re
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OWN_BIN = (HERE.parent / "bin").resolve()
OWN = {OWN_BIN, HERE}
MARKER = "AGENT_DELEGATED_WORKER"
MAX_SCRIPT = 1_000_000

# A typed command that reaches the binary rather than the shell function.
WRAPPERS = r"(?:timeout\s+\S+|env(?:\s+-\S+|\s+\w+=\S*)*|command|exec|xargs(?:\s+-\S+)*|nohup|nice(?:\s+-n\s*\S+)?|caffeinate(?:\s+-\S+)*)"
TYPED_SPAWN = re.compile(
    r"(?:(?:^|[;&|(`]\s*|\s)" + WRAPPERS + r"\s+(?:\w+=\S*\s+)*(?:\S*/)?|(?:^|[\s;&|(`])\S*/)"
    r"(?:claude\s+(?:\S+\s+)*?(?:-p|--print)\b|codex\s+exec\b)")
# A headless spawn written in a script: an argv list (`['claude', '-p']`), a shell string handed to
# os.system or a subprocess, or a shell command line. Text that only mentions the words passes.
_CMD = r"(?:claude\s+[^\n#'\"]*?(?:-p|--print)\b|codex\s+exec\b)"
SCRIPT_SPAWN = re.compile(
    r"""['"](?:\S*/)?claude['"]\s*,\s*(?:['"][^'"\n]*['"]\s*,\s*)*?['"](?:-p|--print)['"]"""
    r"""|['"](?:\S*/)?codex['"]\s*,\s*['"]exec['"]"""
    r"""|\(\s*f?['"](?:\S*/)?""" + _CMD +
    r"""|(?:^[ \t]*|[;&|]\s*|\$\(\s*|`\s*|\b(?:do|then|else)\s+)(?:\w+=\S*\s+)*(?:""" + WRAPPERS + r"""\s+)*(?:\S*/)?""" + _CMD,
    re.M)
# They only look at a file or remove it, so a script among their arguments does not run, unless something runs the output.
LOOKS_AT = {"cat", "grep", "egrep", "rg", "sed", "head", "tail", "wc", "ls", "diff", "cmp", "stat", "rm", "shasum"}
RUNS_OUTPUT = re.compile(r"\|\s*(?:\S*/)?(?:(?:ba|z|da|k)?sh|xargs|parallel|ssh|python3?|node)\b|\beval\b|<\(|`|\$\(")
RUNNERS = {"python", "python3", "bash", "sh", "zsh", "node", "deno", "bun", "ruby", "perl"}


def unquoted(command):
    """The command with quoted text and heredoc bodies blanked: words inside '...', inside a "..." with
    no $( or backtick, or after a << marker are data (a message, a note), not a command position."""
    command = re.sub(r"<<-?\s*['\"]?(\w+)['\"]?.*?^\s*\1\s*$", "<<", command, flags=re.S | re.M)
    command = re.sub(r"'[^']*'", "''", command)
    return re.sub(r'"(?:[^"\\$`]|\\.)*"', '""', command)


def scripts(command):
    """Local files the command runs: the argument of an interpreter, or a ./path or /path executable."""
    out = []
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    # Line breaks vanish in the split, so only a command of one line can prove that a word is a reader's argument.
    may_look = "\n" not in command.strip() and not RUNS_OUTPUT.search(command)
    looking, start = False, True
    for i, tok in enumerate(tokens):
        base = os.path.basename(tok)
        if start and not re.match(r"\w+=", tok):
            looking, start = may_look and tok in LOOKS_AT, False
        skip = looking
        if re.search(r"[;&|]", tok):
            looking, start = False, True
        if skip:
            continue
        if re.fullmatch(r"python3(\.\d+)?|" + "|".join(RUNNERS), base):
            for nxt in tokens[i + 1:i + 4]:
                if nxt.startswith("-"):
                    continue
                out.append(nxt)
                break
        elif (tok.startswith(("./", "/", "~/")) and os.path.splitext(tok)[1] in (".py", ".sh", ".mjs", ".js", ".ts", "")):
            out.append(tok)
    return out


def spawning_script(command, cwd):
    for s in scripts(command):
        p = Path(os.path.expanduser(s))
        if not p.is_absolute():
            p = Path(cwd) / p
        try:
            p = p.resolve()
            if OWN & set(p.parents) or not p.is_file() or p.stat().st_size > MAX_SCRIPT:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if SCRIPT_SPAWN.search(text) and MARKER not in text:
            return str(p)
    return ""


ROLES_FILE = HERE.parent / "contracts" / "agent_roles.json"
HC_RUN = re.compile(r"(?:^|[;&|(`]\s*|\s)hc\s+run\b")


def role_launch(command):
    """The role an `hc run` in this command starts, or ""."""
    if not HC_RUN.search(command):
        return ""
    try:
        roles = [r for r in json.loads(ROLES_FILE.read_text())["roles"] if r.get("space")]
    except (OSError, ValueError, KeyError):
        return ""
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    for i in range(len(tokens) - 1):
        if tokens[i] != "hc" or tokens[i + 1] != "run":
            continue
        args, j, program = tokens[i + 2:], 0, ""
        names, labels = set(), set()
        while j < len(args):
            a = args[j]
            if a in (";", "&&", "||", "|"):
                args = args[:j]
                break
            if a in ("--name", "--label", "--cwd", "--on", "--parent", "--timeout") and j + 1 < len(args):
                (names if a == "--name" else labels if a == "--label" else set()).add(args[j + 1].lower())
                j += 2
                continue
            if a.startswith("--name="):
                names.add(a.split("=", 1)[1].lower())
            elif a.startswith("--label="):
                labels.add(a.split("=", 1)[1].lower())
            elif not a.startswith("-") and not program:
                program = a.lower()
            j += 1
        own = " ".join(args)
        said = command if re.search(r"\$|`|<", own) else own  # a brief it reads from a file or a variable stands elsewhere
        for r in roles:
            role = r["role"].lower()
            if role in names or f"role={role}" in labels or program == role or \
                    (r.get("skill") and r["skill"] in said):
                return r["role"]
    return ""


AGENT_WORD = re.compile(r"(?:^|[/\s\"'\[,])(?:claude|codex)(?:-launch\.py)?(?=$|[\s\"',\]])")
HERDR_NEW = re.compile(r"(?:^|[;&|(`]\s*|\s)herdr-app\s+do\s+(space\.new|tab\.new)\b")
TOP_LEVEL_OK = "HERDR_TOP_LEVEL=simon-asked"


def visible_login(command, kind):
    try:
        words = shlex.split(command)
        if words[:3] != ['herdr-app', 'do', kind]:
            return False
        args = words[3:]
        if len(args) == 1:
            opts = json.loads(args[0])
        else:
            if len(args) % 2 or len(set(args[::2])) != len(args[::2]) or not all(k.startswith('--') for k in args[::2]):
                return False
            opts = dict(zip((k[2:] for k in args[::2]), args[1::2]))
            opts['argv'] = json.loads(opts['argv'])
        if (opts.get('argv') != ['claude','/login'] or not os.path.isabs(opts.get('folder','')) or
                opts.get('focus') not in (True,False,'true','false')):
            return False
        if kind == 'space.new':
            return (set(opts) == {'name','machine','folder','tab','argv','focus'} and
                    opts['name'].startswith('Login ') and opts['tab']=='claude-login')
        return (set(opts) == {'space','name','folder','argv','focus'} and opts['space'] and opts['name']=='claude-login')
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def surface_agent(command, m):
    # Exclude display metadata when the action has one complete structured argv.
    tail = command[m.end():]
    try:
        args = shlex.split(tail)
        if len(args) == 1:
            opts = json.loads(args[0])
            if 'task' in opts:
                return AGENT_WORD.search(tail)
            argv = opts['argv']
        elif len(args) % 2 == 0 and '--task' not in args[::2] and all(k.startswith('--') for k in args[::2]) and args[::2].count('--argv') == 1:
            argv = json.loads(args[args.index('--argv') + 1])
        else:
            return AGENT_WORD.search(tail)
        if isinstance(argv,list) and all(isinstance(v,str) for v in argv):
            return any(AGENT_WORD.search(v) for v in argv)
    except (IndexError, KeyError, TypeError, ValueError):
        pass
    return AGENT_WORD.search(tail)


def parentless_launch(command):
    """How this command starts a claude/codex terminal with no parent, or ""."""
    if TOP_LEVEL_OK in command:
        return ""
    m = HERDR_NEW.search(command)
    if (m and ('"argv"' in command.replace("'", '"') or "--argv" in command)
            and surface_agent(command, m) and not visible_login(command.strip(), m.group(1))):
        return f"`herdr-app do {m.group(1)}` starts the agent in a new space or tab"
    if not HC_RUN.search(command):
        return ""
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    for i in range(len(tokens) - 1):
        if tokens[i] != "hc" or tokens[i + 1] != "run":
            continue
        args = []
        for a in tokens[i + 2:]:
            if a in (";", "&&", "||", "|"):
                break
            args.append(a)
        if "--no-parent" in args and any(AGENT_WORD.search(a) for a in args):
            return "`hc run --no-parent` starts the agent with no parent"
    return ""


HC_EXEC = re.compile(r"(?:^|[;&|(`]\s*|\s)hc\s+exec\b([^;&|`]*)")


def hc_exec_without_stdin(command):
    """True when text is piped or redirected into an `hc exec` that lacks -i/--stdin (it would read nothing)."""
    flat = unquoted(command)
    for m in HC_EXEC.finditer(flat):
        args = m.group(1).split(" -- ")[0]
        if re.search(r"(?:^|\s)(?:--stdin|-[A-Za-z]*i[A-Za-z]*)(?:\s|$)", args):
            continue
        before = flat[:m.start() + (1 if flat[m.start()] in ";&|(`" else 0)].rstrip()
        piped = before.endswith("|") and not before.endswith("||")
        redirected = re.search(r"(?:^|\s)<(?!<)\s*\S", m.group(1)) is not None or "<<" in m.group(1)
        if piped or redirected:
            return True
    return False


HC_REACH = re.compile(r"(?:^|[;&|(`]\s*|\s)hc\s+(exec|put|file)\b([^;&|`]*)")
# A machine under his sleep order gets no message, read or login either.
SLEEP_REACH = re.compile(r"(?:^|[;&|(`]\s*|\s)hc\s+(send|get|read|run|keys|kill|wait|label)\b([^;&|`]*)")
SSH_REACH = r"(?:^|[;&|(`]\s*|\s)(?:ssh\s+(?:-[A-Za-z]+(?:\s+\S+=\S+)?\s+)*(?:\S+@)?%s(?=\s|$)|(?:scp|rsync)\s[^;&|`]*(?<![\w.-])%s:)"


def reaches_left_alone(command):
    """(machine, why) when an `hc exec`, `hc put` or `hc file` in this command would reach a machine Simon ruled out or put to
    sleep, else ("", ""): the same rule as machine_allocator.closed, for a command an agent types itself. A target held in
    a shell variable counts when the command names the machine (23 Dec 2026: `for m in <vps> <box>; do hc exec --on
    $m` ran on a machine Simon had ruled out, because the switch covered only placement)."""
    flat = unquoted(command)
    if not re.search(r"\b(?:hc|ssh|scp|rsync)\s", flat):
        return "", ""
    calls = [m.group(2).split(" -- ")[0] for m in HC_REACH.finditer(flat)]
    quiet = [m.group(2).split(" -- ")[0] for m in SLEEP_REACH.finditer(flat)]
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
    import machine_allocator
    for name, why in sorted(machine_allocator.left_alone().items()):
        asleep, exact = why == "quiet on his order", re.escape(name)
        if asleep and (re.search(SSH_REACH % (exact, exact), flat) or any(
                re.search(r"--on[= ]\s*['\"]?" + exact + r"(?![\w.-])|(?:^|\s)['\"]?" + exact + r"/t\w+", c) for c in quiet)):
            return name, why
        word = re.compile(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])")
        if any(re.search(r"--on[= ]\s*['\"]?" + re.escape(name) + r"(?![\w.-])|(?:^|\s)['\"]?" + re.escape(name) + r"/t\w+", c)
               or ("$" in c and word.search(command)) for c in calls):
            return name, why
    return "", ""


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))
    return 0


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if payload.get("tool_name") != "Bash":
            return 0
        command = payload.get("tool_input", {}).get("command", "")
        if not isinstance(command, str) or not command.strip():
            return 0
        if hc_exec_without_stdin(command):
            return deny(
                "Blocked: `hc exec` gives the program an empty stdin unless it has `-i`/`--stdin`, so this pipe or "
                "redirect delivers nothing (a staged file lands empty, exit 0). Add `-i` (`... | hc exec -i --on <m> "
                "-- <cmd>`), or copy the file with `hc file write --on <machine> <absolute path>` "
                "(references/parallelization.md § Herdr spaces).")
        machine, why = reaches_left_alone(command)
        if machine and why == "quiet on his order":
            return deny(
                f"Blocked: Simon sleeps beside {machine} and ordered it quiet, so nothing runs there and nothing asks it anything, a "
                "read included. Use another machine, or report the step as waiting. His word that he is awake lifts this.")
        if machine:
            return deny(
                f"Blocked: Simon ruled out {machine} (\"runs\": [\"none\"] in ~/.config/agents/machines.json), so nothing "
                "runs there, a dry run included. Leave that machine out and use another, or report the step as not done "
                "there. Only Simon's word changes the registry row; that lifts every block at once.")
        runs = command
        if "<<" in command:  # a launch named in a note, a brief or a test being written is text
            sys.path.insert(0, str(HERE.parent / "bin"))
            import kpi
            runs = kpi.executed(command)
        role = role_launch(runs)
        if role:
            return deny(
                f"Blocked: `hc run` starts the {role} role agent as the caller's child, so Herdr shows it as a row "
                f"under the caller, not its own Team agent, and it ends with the caller. Run "
                f"`python3 ~/.agents/bin/agent_roles.py send {role} --cwd <repo> \"<message>\"` instead: it sends "
                "to the live one, or starts it top-level in its own tab of its role's space "
                "(references/parallelization.md § Agent roles).")
        how = parentless_launch(runs)
        if how:
            return deny(
                f"Blocked: {how}, so its terminal has `parent: null` and Herdr's Agents sidebar shows it as a "
                "top-level row, not under the agent that launched it. Start it as your child instead: "
                "`python3 ~/.agents/bin/worker_launch.py --name <slug> --cwd <absolute dir> [--on <machine>] "
                "--boundary <b> \"<brief>\"` (references/parallelization.md § Herdr spaces). Only for a space "
                "Simon asked to work in himself, prefix the command with HERDR_TOP_LEVEL=simon-asked.")
        if MARKER in command:
            return 0
        cwd = payload.get("cwd") or os.getcwd()
        where = ""
        if TYPED_SPAWN.search(unquoted(command)):
            where = "this command starts the binary directly (a wrapper or path skips the launcher function)"
        else:
            script = spawning_script(command, cwd)
            if script:
                where = f"{script} spawns it without the marker"
        if not where:
            return 0
    except Exception:
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"Blocked: a headless claude/codex session outside the launcher: {where}. It would count as "
                "one of Simon's sessions: ledger records, a plan, and an unlearned transcript the reaper "
                "keeps forever.\nInstead: set AGENT_DELEGATED_WORKER=1 in the child's environment (prefix the "
                "command, or pass env={**os.environ, 'AGENT_DELEGATED_WORKER': '1'} in the script), or run "
                "`~/.agents/bin/claude-launch.py -p ...` / `codex-launch.py exec ...`."
            ),
        }
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
