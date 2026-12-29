#!/usr/bin/env python3
"""
Deny a shell command that changes what Simon is looking at, unless his own last message asks for it, and one that
types into another terminal while a question or a permission dialog is open there.

WHY: every hand-off between the Orchestrator and the Reviewer ended in `space.select`, so his view jumped while
he was typing (2026-12-22: "midway through me typing something, you switch me around to a different view ... we
should just rely on herder's notifications"). Herdr plays a sound and posts a toast when an agent needs him or
finishes out of his sight, and moves only when he clicks it (`sounds` in ~/.config/herdr-app/AGENTS.md).

Claude Code counts a key press on an open question as the person's own answer (29 Dec 2026: an agent's `hc keys`
answered one, and the answer read like his). So, with no exception and whatever his last message says: `hc keys`,
`hc interrupt` (the stop key answers with no), `hc attach` and `hc send --force`, also through bin/herdr.py, and
`herdr-app do terminal.send_key`, `terminal.paste` and `terminal.paste_image`, while the terminal is blocked or its state
can't be read (a paste names no terminal, so it is always refused). hooks/bash-guards.sh hands a Monitor command on as a Bash call. Programs
of this config that answer a dialog of their own start call `hc` themselves and are not read.
Not covered: `hc connect`, a command built in a variable or piped or `<<<`-fed into a shell, one started through
`caffeinate`, `script`, `gtimeout` or `make`, `import herdr as`, a `send` imported from it, and a dialog that opens
after this check ran.

WHAT IT DENIES:
  - `herdr-app do` with a command in VIEW (space.select, tab.select, agent.focus, pane.focus ...);
  - `herdr-app do space.new|tab.new` without `focus: false`: Herdr shows a new space or tab at once by default;
  - `claude_login.py open --show`;
  - macOS `open` without `-g`/`-j`, and an osascript that activates an app or shows a dialog.
The same inside `sh -c`, `eval`, `$(...)`, ssh, `hc exec`/`hc run`, inline code and a script the command runs.

WHAT PASSES: the same command when the newest message he typed here, at most ASK_S old, asks for that thing: a show
word (show, open, switch, take me ...) near its name, or "show it" (asked()). A relay or a brief is not his message,
and no variable, flag or prefix opens the guard, since the agent types those itself.
A throwaway window (HERDR_APP_HOME set in the command to another folder) passes: it is not his.
The visible test browser keeps its own rule (references/browser-debugging.md § The test browser).
Text that only names a command passes. Fails OPEN on anything malformed: a guard that breaks the session gets
switched off. The typing refusal fails CLOSED: a command that types and can't be judged is refused.
"""
import ast
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "bin"))
ASK_S = 600
VIEW = {"space.select", "space.next", "space.prev", "tab.select", "tab.next", "tab.prev", "agent.focus", "agent.next",
        "agent.prev", "agent.select", "pane.focus", "pane.go", "pane.zoom", "terminal.show", "terminal.peek",
        "terminal.search", "layout.select", "layout.show", "layout.toggle", "layout.hide",
        "mod.open", "app.help", "app.welcome", "app.whats_new", "app.feedback",
        "app.palette", "app.settings", "app.reset", "app.hide", "app.hide_others", "app.show_all", "app.restart",
        "app.quit", "window.close", "window.minimize", "window.maximize"}
NEW = {"space.new", "tab.new"}
SHOWN = {"terminal.open", "pane.split"}  # no `focus` option: they appear where he is, unless a pane of another tab is named
QUICK = re.compile(r"herdr-app|claude_login|osascript|\bopen\b|\bgh\b|\bhc\b|\bherdr\b|\.(?:py|sh|mjs|js)\b")
KEYS = "keys"  # in place of `login`: this one types into the terminal it names
KEY_VERBS = {"keys", "interrupt", "attach"}
APP_TYPES = r"terminal\.(?:send_key|paste_image|paste)"  # what herdr-app types into a terminal
TYPES = re.compile(r"\bhc\b[^\n;&|]*\b(?:keys|interrupt|attach)\b|\bhc\b[^\n;&|]*\bsend\b[^\n;&|]*--force|"  # for a line
                   r"\bherdr-app\b[^\n;&|]*" + APP_TYPES)                                               # nobody could read
CALL = r"""\b(?:run|call|Popen|check_\w+|system|popen|exec\w*|spawn\w*)\(\s*\[?\s*f?['"]"""  # a program started from code
ONE_STRING = r"(?:" + CALL + r"""|\bsystem\s+['"])"""  # and perl's `system "..."`
TYPES_IN_CODE = re.compile(r"""['"](?:[^'"\s]*/)?hc['"]\s*,\s*['"](?:keys|interrupt|attach)['"]|"""
                           r"""\bherdr\.(?:keys|interrupt|attach)\(|\bfrom herdr import [^\n]*\b(?:keys|interrupt|attach)\b|"""
                           + ONE_STRING + r"""[^'"]*\bhc\s+(?:keys|interrupt|attach)\b|"""
                           + ONE_STRING + r"""[^'"\n]*\bhc\s+send\b[^\n]*--force|"""
                           + CALL + r"""(?:[^'"\n]*/)?herdr-app\b[^\n]*""" + APP_TYPES + "|"
                           r"""\bherdr\.(?:send|call)\([^)\n]*(?:--force|['"](?:keys|interrupt|attach)['"])|"""
                           r"""['"](?:[^'"\s]*/)?hc['"]\s*,\s*['"]send['"][^\]\n]*--force""")
HC_VALUE = {"--name", "--cwd", "--on", "--label", "--parent", "--timeout", "--env"}  # options of `hc run|exec` that take a word
STDIN_BODY = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n(.*?)^\s*\2\s*$", re.S | re.M)
SHELLS = ("bash", "sh", "zsh")
# What an agent's process is called: `claude`, the launcher `claude-launch.py`, the native `claude/versions/<n>`.
AGENT = re.compile(r"(?:^|/)(?:claude|codex)(?:[-.][\w.-]*)?$|/claude/versions/")
OPEN_THERE = "a question for him is open there; only he answers it. Write to the agent's parent instead."
# The same calls written as an argv list or a string in code.
IN_CODE = re.compile(CALL + r"""herdr-app['"]?[\s,]+\[?['"]?do['"]?[\s,]+['"]?(""" + "|".join(sorted(map(re.escape, VIEW))) + r")\b")
OPEN_IN_CODE = re.compile(CALL + r"""(?:/usr/bin/)?open(?:['"]\s*,\s*\[?|\s+)(?!\s*['"]?-[a-zA-Z]*[gj])""")
BEHIND = re.compile(r"-[A-Za-z]*[gjh][A-Za-z]*|--(?:background|hide|help)")  # open(1): -g and -j stay behind
SCRIPT_VIEW = re.compile(r"\bactivate\b|\bset\s+frontmost\b|\bdisplay\s+(?:dialog|alert)\b|\breveal\b", re.I)
CODE = {"python", "python3", "node", "deno", "bun", "ruby", "perl"}
SHOW = re.compile(r"\b(?:show|open(?! (?:an? |the )?(?:new )?(?:prs?|tickets?|issues?)\b)|reveal|select|bring|focus(?! on\b)|"
                  r"switch(?= (?:me |back |over )*(?:to|into)\b)|(?:take|put|get|move) me|pull up|(?:go|jump) (?:back |over )?to|"
                  r"(?:let me|can i|want to|wanna) (?:see|look at))\b(?! (?:me )?(?:if|whether|what|how|why|when)\b)", re.I)
# "don't switch me", "why did it switch", "you switch me around": he describes or refuses a switch.
REFUSED = re.compile(r"\b(?:don'?t|do not|doesn'?t|didn'?t|not|never|stop|no|without|auto\w*|keeps?|why)\b|"
                     r"^(?!.*\b(?:can|could|would|will|want|need|like|if|please)\b).*\byou\s+(?:\w+\s+)?$", re.I)
FILES = {"screenshot", "screenshots", "image", "images", "picture", "pictures", "video", "videos", "pdf", "report", "file",
         "files", "folder", "finder", "mockup", "mockups", "simulator", "browser", "chrome"}  # what he calls an opened file or app
LOGIN = re.compile(r"\b(?:log|sign)(?:ging|ing|ged|ed)?[\s-]*(?:me[\s-]+)?(?:back[\s-]+)?in(?:to)?\b|\blogin\b"
                   r"|\bswitch(?:ing|ed)?\b[^.?!\n]{0,60}(?:\b(?:subs?(?!-)|subscriptions?|accounts?)\b(?!\s+(?:button|link|screen|page|menu|flow|row)s?\b)|\S@)", re.I)
THIS = re.compile(r"\s+(?:me\s+|up\s+)*(?:to\s+)?(?:it|that|this|them)\b(?:\s+(?:tab|space|terminal|agent|window|one|"
                  r"file|page|screen|now|please|pls|up|again))*\s*(?:[.,!?;]|$)", re.I)
COMMON = {"the", "new", "and", "for", "tab", "space", "agent", "main", "app", "home", "user", "users", "simon", "dev", "tmp",
          "file", "open", "show", "png", "pdf", "html", "http", "https", "www", "com", "applications", "contents", "with"}


def _parser():
    spec = importlib.util.spec_from_file_location("secret_echo_guard", HERE / "secret-echo-guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def options(args):
    """(command, its options) of `herdr-app do`: `--key value` words, one JSON object, or JSON naming the command."""
    name, rest = (args[0], args[1:]) if args and not args[0].startswith("{") else ("", args)
    if rest and rest[0].startswith("{"):
        try:
            got = json.loads(rest[0])
        except ValueError:  # the agent's shell fills it in: judged on the text
            got = {"focus": False} if re.search(r"""focus\W{1,4}false""", rest[0], re.I) else {}
        return name or str(got.get("command") or got.get("name") or ""), got
    got = {}
    for i, word in enumerate(rest):
        if word.startswith("--"):
            key, eq, value = word[2:].partition("=")
            got[key] = value if eq else (rest[i + 1] if i + 1 < len(rest) else "")
    return name, got


def typed_into(args):
    """The terminal the words after `hc` would type a key or forced text into ("" when they name none), else None."""
    while args and args[0].startswith("-"):
        args = args[2 if args[0] == "--timeout" else 1:]
    if not args:
        return None
    verb, rest = args[0], args[1:]
    options = rest[:rest.index("--")] if "--" in rest else rest
    if "--help" in options or (verb == "attach" and "--observe" in options) \
            or not (verb in KEY_VERBS or verb == "send" and "--force" in options):
        return None
    i = 0
    while i < len(rest):
        if rest[i] == "--":
            return rest[i + 1] if i + 1 < len(rest) else ""
        if not rest[i].startswith("-"):
            return rest[i]
        i += 2 if rest[i] in ("--if", "--timeout", "--history") else 1
    return ""


def closed_to_keys(address):
    """True while nothing may be typed there: it shows a question or a permission dialog, or that can't be read."""
    try:
        if not re.fullmatch(r"(?:[\w.-]+/)?[A-Za-z0-9_][\w-]*", address):
            return True
        import herdr
        reply = herdr.get(address, timeout=8)
        seen = reply.data if reply.ok and isinstance(reply.data, dict) else {}
        if not seen.get("address"):
            return True
        state = (seen.get("status") or {}).get("state")
        if state:
            return state == "blocked"
        runs = (seen.get("foreground") or {}).get("argv") or seen.get("argv") or []
        return any(AGENT.search(str(w)) for w in runs[:3])  # an agent that says no state, say behind its start dialog
    except Exception:  # noqa: BLE001 - not read is not safe
        return True


def keep_sends(command, cwd, typed):
    """The messages of a refused command to the terminals it would have typed into are kept and go out once the question is closed
    (bin/session-reaper.py relay_lost). Said in the refusal; "" when there were none or they could not be kept."""
    try:
        import agent_sends
        import worker_liveness
        now = time.time()
        texts = [dict(to=to, text=text, at=now + n / 1000) for n, (to, text) in enumerate(agent_sends.sends_in(command, cwd)[0])
                 if to in typed and text.strip()]
        if not texts:
            return ""
        worker_liveness.keep_texts(os.environ.get("HC_TERMINAL_ID") or "program", texts)
        return " Your message is kept and goes out by itself when that question is closed; don't send it again."
    except Exception:  # noqa: BLE001 - the refusal stands without it
        return ""


def view_changes(command, cwd="", depth=0, parser=None):
    """[(what, the names of the thing it shows, login)] for each part of the command that moves his view, and
    (what, [terminal], KEYS) for each that types into a terminal."""
    if depth > 4 or not QUICK.search(command):
        return []
    P = parser or _parser()
    away = ""  # an exported HERDR_APP_HOME
    out, todo = [], [P.parse(command)]
    while todo:
        for cmd in todo.pop():
            todo += cmd.substs
            raw = cmd.texts()
            words, _ = P.effective(raw)
            while words and re.fullmatch(r"\d+(?:\.\d+)?[smhd]", words[0]):  # `timeout 8s <command>`
                words, _ = P.effective(words[1:])
            if not words:
                continue
            if words[0] == "cd" and len(words) > 1:
                cwd = os.path.join(cwd or ".", os.path.expanduser(words[1]))
            elif words[0] == "export":
                away = next((w.partition("=")[2] for w in words if w.startswith("HERDR_APP_HOME=")), away)
            elif words[0] == "find":
                words = next((words[i + 1:] for i, w in enumerate(words) if w in ("-exec", "-execdir", "-ok")), words)
            base, args = os.path.basename(words[0]), words[1:]
            at = next((i for i, w in enumerate(words) if os.path.basename(w) == "herdr.py" or w == "-mherdr"
                       or w == "herdr" and words[i - 1:i] == ["-m"]), None)  # the gateway, wherever it stands
            typed = typed_into(args) if base == "hc" else typed_into(words[at + 1:]) if at is not None else None
            if typed is not None:
                out.append((KEYS, [typed], KEYS))
            inner, machine = P.shell_body(words), ""
            if inner is None and base == "ssh":
                inner = " ".join(args)
            elif inner is None and base == "hc" and args[:1] in (["exec"], ["run"]):
                i = 1
                while i < len(args) and args[i].startswith("-") and args[i] != "--":
                    machine = args[i + 1] if args[i] == "--on" and i + 1 < len(args) else args[i][5:] if args[i].startswith("--on=") else machine
                    i += 2 if args[i] in HC_VALUE else 1
                tail = args[i + 1:] if args[i:i + 1] == ["--"] else args[i:]
                inner = tail[0] if len(tail) == 1 else shlex.join(tail)
            if inner:
                if base == "ssh":  # the command starts after its options and the host
                    k = 0
                    while k < len(args) and args[k].startswith("-"):
                        k += 2 if re.fullmatch(r"-[bcDEeFIiJLlmOopQRSWw]", args[k]) else 1
                    inner = " ".join(args[k + 1:])
                for what, targets, kind in view_changes(inner, cwd, depth + 1, P):
                    if kind == KEYS and base == "ssh":  # a terminal of a machine that hc may know by another name: unread
                        targets = [""]
                    elif kind == KEYS and machine and targets[0] and "/" not in targets[0]:
                        targets = [f"{machine}/{targets[0]}"]
                    out.append((what, targets, kind))
                continue
            if base in SHELLS and not any(not a.startswith("-") and a != "\x00" for a in args):  # a shell that reads a heredoc
                for found in STDIN_BODY.finditer(command):
                    out += view_changes(found.group(3), cwd, depth + 1, P) if found.group(3) != command else []
            home = next((w.partition("=")[2] for w in raw if w.startswith("HERDR_APP_HOME=")), away)
            if base == "herdr-app" and args[:1] == ["do"]:
                name, opts = options(args[1:])
                verb = name.partition(":")[0] or next(iter(re.findall(APP_TYPES, " ".join(args))), "")
                if re.fullmatch(APP_TYPES, verb):  # also in a throwaway window: its terminals are the real ones
                    inner_opts = opts.get("args") if isinstance(opts.get("args"), dict) else opts
                    out.append((KEYS, [str(inner_opts.get("terminal") or "") if verb == "terminal.send_key" else ""], KEYS))
                    continue
                if home and os.path.realpath(os.path.expanduser(home)) != os.path.realpath(
                        os.path.expanduser("~/.config/herdr-app")):
                    continue
                if name.partition(":")[0] in VIEW:
                    out.append((f"`herdr-app do {name}`", [str(v) for v in opts.values()], False))
                elif name in NEW and str(opts.get("focus")).lower() != "false":
                    out.append((f"`herdr-app do {name}` without `focus: false`",
                                [str(opts.get(k) or "") for k in ("name", "tab")], False))
                elif name.partition(":")[0] in SHOWN and not opts.get("pane"):
                    out.append((f"`herdr-app do {name}`", [str(opts.get("name") or "")], False))
            elif base == "gh" and ("--web" in args or "-w" in args and args[:2] != ["run", "list"]):  # there -w is --workflow
                out.append(("`gh --web`", [], False))
            elif base == "open" and words[0] == "open" and re.search(r"(?m)(?:^|[;&{]\s*)(?:function\s+)?open\s*\(\)\s*\{", command):
                pass  # a shell function of that name, defined in this text: what it runs is judged by itself
            elif base == "open" and (args or "xargs" in raw):
                own_args = args[:args.index("--args")] if "--args" in args else args
                if not any(BEHIND.fullmatch(a) for a in own_args):
                    out.append(("`open` without `-g`", [a for a in own_args if not a.startswith("-")], False))
            elif base == "osascript" and SCRIPT_VIEW.search(" ".join(args) or command):
                out.append(("an osascript that brings an app or a dialog forward", args, False))
            out += _code(base, args, raw, command, cwd, depth, P)
    return out


def _python_calls(text, heredoc=False):
    """The calls Python TEXT makes that start a program, as code: a call quoted in a text it edits is no call.
    Text that is not Python comes back whole."""
    if heredoc:
        body = re.search(r"python3?(?:\.\d+)?\s+-?\s*<<-?\s*(['\"]?)(\w+)\1[^\n]*\n(.*?)^\s*\2\s*$", text, re.S | re.M)
        if not body or text.count("<<") != 1:
            return text
        text = body.group(3)
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return text
    calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "herdr":
            calls.append(ast.unparse(node))
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
            if re.fullmatch(r"run|call|Popen|check_\w+|system|popen|exec\w*|spawn\w*", name) or ast.unparse(node.func).startswith("herdr."):
                calls.append(ast.unparse(node))
    return "\n".join(calls)


def _code(base, args, raw, command, cwd, depth, P):
    """View changes in the code this command runs: a script file, `-c`/`-e` text, or a heredoc it reads."""
    if base == "claude_login.py" or any(os.path.basename(a) == "claude_login.py" for a in args[:2]):
        return [("`claude_login.py open --show`", [], True)] if "--show" in args else []
    code = re.fullmatch(r"python3?(?:\.\d+)?", base) or base in CODE or base in ("bash", "sh", "zsh", "source", ".")
    texts, path = [], ""
    if code:
        inline = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-c", "-e", "--eval")), None)
        path = "" if inline is not None else next((a for a in args if not a.startswith("-") and a != "\x00"), "")
        if inline is not None:
            texts.append(inline)
        elif not path or path.startswith("<"):
            texts.append(command)  # it reads its program from stdin
    elif "/" in raw[0]:
        path = raw[0]
    if path and not path.startswith("<"):
        file = Path(os.path.expanduser(path))
        file = file if file.is_absolute() else Path(cwd or ".") / file
        own = {(HERE.parent / d).resolve() for d in ("bin", "hooks")} | {
            Path.home() / ".agents" / d for d in ("bin", "hooks")}
        try:
            if file.is_file() and file.stat().st_size < 1_000_000 and file.resolve().parent not in own \
                    and not (file.name.endswith(".test.py") or "contracts" in file.parts):
                texts.append(file.read_text(errors="ignore"))
        except OSError:
            pass
    out = []
    for text in texts:
        if base.startswith("python") or path.endswith(".py"):
            text = _python_calls(text, text is command)
        if TYPES_IN_CODE.search(text):  # which terminal it means can't be read from code
            out.append((KEYS, [""], KEYS))
        if text is not command and (base in ("bash", "sh", "zsh", "source", ".") or path.endswith(".sh")
                                    or re.match(r"#!.*\b(?:ba|z)?sh\b", text)):
            out += view_changes(text, cwd, depth + 1, P)
            continue
        m = IN_CODE.search(text)
        if m:
            out.append((f"`herdr-app do {m.group(1)}` in the code it runs", [], False))
        elif OPEN_IN_CODE.search(text):
            out.append(("`open` without `-g` in the code it runs", [], False))
    return out


def names_of(what, targets):
    """The words he may use for these targets: the ids themselves, the names Herdr shows for them, and for a file or
    an app what he would call one."""
    words = set(targets)
    if any(re.fullmatch(r"(?:\S+/)?t\w+|sp\w{20,}|p\w{20,}|\d+", t) for t in targets):
        try:
            layout = json.loads(subprocess.run(["herdr-app", "ls"], capture_output=True, text=True, timeout=3,
                                               stdin=subprocess.DEVNULL).stdout or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            layout = {}
        for i, space in enumerate(layout.get("spaces") or [], 1):
            if {space.get("id"), str(i)} & set(targets):
                words.add(space.get("name") or "")
                words |= {t.get("name") or "" for t in space.get("tabs") or [] if len(space["tabs"]) == 1}
            for tab in space.get("tabs") or []:
                terminals = {str(t.get(k)) for t in tab.get("terminals") or [] for k in ("terminal", "pane")}
                if ({tab.get("id")} | terminals) & set(targets):
                    words |= {tab.get("name") or ""} | {t.get("name") or "" for t in tab.get("terminals") or []}
    out = set(FILES) if "herdr-app" not in what else set()
    for word in words:
        out |= {w for w in re.findall(r"[a-z0-9#]+", word.lower()) if (len(w) > 2 or w[0] in "t#") and w not in COMMON}
    return out


def asked(text, names, login=False):
    """Whether his message asks to see one of these names, or "it"; a negated ask ("don't switch me") is none."""
    if login:
        return any(not REFUSED.search(re.split(r"[.,;:!?\n]", text[:m.start()])[-1]) for m in LOGIN.finditer(text))
    text = re.sub(r"\bwhy (?:don'?t|not) (?:you )?", "please ", text, flags=re.I)
    for m in SHOW.finditer(text):
        after = re.split(r"[.;!?\n]", text[m.end():])[0][:80]
        thing = re.split(r"\b(?:for|in|from|by|with)\b", after)[0]  # "the diff for the shop" is a diff
        if REFUSED.search(re.split(r"[.,;:!?\n]", text[:m.start()])[-1]):
            continue
        if THIS.match(after) or names & set(re.findall(r"[a-z0-9#]+", thing.lower())):
            return True
    return False


def last_typed(path, now=None):
    """His newest message in this chat when it is at most ASK_S old, else ''."""
    import ask_binding
    import reply_shape
    ask_binding.TAIL_BYTES = 16 << 20
    found = ask_binding.prompts(path)
    if not found:  # a Codex rollout, which carries no Claude user entries
        text, his, first = reply_shape.latest_prompt(path)
        return text if his and not (first and os.environ.get("AGENT_DELEGATED_WORKER") == "1") else ""
    if reply_shape.is_launch_brief(found[-1]["text"].strip()) or (os.environ.get("AGENT_DELEGATED_WORKER") == "1" and len(found) == 1):
        return ""  # the brief its supervisor sent
    return found[-1]["text"] if (now or time.time()) - found[-1]["ts"] <= ASK_S else ""


def main():
    try:
        payload = json.load(sys.stdin)
        command = (payload.get("tool_input") or {}).get("command")
        if payload.get("tool_name") != "Bash" or not isinstance(command, str):
            return 0
        try:
            found = view_changes(command, payload.get("cwd") or "")
        except Exception:  # noqa: BLE001 - a line that types and can't be read is refused, anything else passes
            found = [(KEYS, [""], KEYS)] if TYPES.search(command) else []
        typed = [targets[0] for _, targets, kind in found if kind == KEYS]
        refused = any(map(closed_to_keys, typed))  # stops at the first, so a hung hc can't outlast the hook's limit
        if typed:
            import orchestrator_log
            orchestrator_log.signal("typed-call", refused=refused)
        if refused:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                     "permissionDecisionReason": OPEN_THERE + keep_sends(command, payload.get("cwd") or "", typed)}}))
            return 0
        found = [one for one in found if one[2] != KEYS]
        if not found:
            return 0
        path = payload.get("transcript_path") or ""
        text = last_typed(path) if path and os.access(path, os.R_OK) else ""
        left = [what for what, targets, login in found if not (text and asked(text, names_of(what, targets), login))]
    except Exception:  # noqa: BLE001 - fail open
        return 0
    if left:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"This changes what Simon is looking at while he may be typing: {'; '.join(dict.fromkeys(left))}. His last "
                "message does not ask to see it. Leave his view alone: Herdr's sound and toast tell him when an agent "
                "needs him, and your reply names the space and tab, or the file's path. For a new tab or space add "
                "`focus: false`; for macOS `open` add `-g`. When he asks for it (\"show me the Reviewer\"), the same "
                "command passes. (rules/communication.md, references/parallelization.md § Herdr spaces)")}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
