#!/usr/bin/env python3
"""The one definition of "a skill ran", for both hosts: Claude's Skill tool call, or a read of the skill's
canonical SKILL.md (Codex has no Skill tool, so rules/skills-workflow.md has it read the file and follow it).

Every check that asks whether a skill ran reads this: bin/agent_runtime.py maps a Codex shell read to the
Skill event hooks/intent-ledger.sh receipts, bin/skill_match.py reads transcripts.
Only a recorded tool event counts, never text an agent typed: a shell command counts only when a reader
(cat, sed without -i, head, ...) opens the SKILL.md, so `echo .../SKILL.md` or a hand-written receipt line
records nothing.

  invoked(tool_name, tool_input) -> ["sk:<name>", ...]   the skills that tool event ran, in order, no repeats
"""
from pathlib import Path
import os
import re
import shlex
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "contracts"))
from skill_naming import OLD_NAMES

PATH = re.compile(r"(?:skills|work)/(sk|sk-work)/skills/([a-z0-9-]+)/SKILL\.md")  # sk-work lives in work/
READERS = {"cat", "sed", "head", "tail", "nl", "less", "more", "bat", "awk"}
SHELLS = {"Bash", "exec_command"}
SPLIT = re.compile(r"&&|\|\||[;|&\n]")


def _may_name(command, word):
    """False when no shell word of `command` can hold `word`: a shell joins "SKI"LL.md and SK\\ILL.md into one word, so
    the quotes and backslashes go first. Splitting every command into words took most of `kpi.py trend`."""
    return word in command.replace('"', "").replace("'", "").replace("\\", "")


def _name(plugin, name):
    return plugin + ":" + name


def _shell_reads(command):
    out = []
    if not _may_name(command, "SKILL.md"):
        return out
    for seg in SPLIT.split(command):
        try:
            words = shlex.split(seg)
        except ValueError:
            words = seg.split()
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]  # VAR=value prefixes
        if not words or words[0].rsplit("/", 1)[-1] not in READERS:
            continue
        if words[0].endswith("sed") and any(w == "--in-place" or re.match(r"^-[a-zA-Z]*i", w) for w in words[1:]):
            continue  # an in-place edit writes the skill, it does not run it
        for w in words[1:]:
            m = PATH.search(w)
            if m:
                out.append(_name(*m.groups()))
    return out


def native_reads(command, cwd, output):
    """Code mode dispatches a native Bash post-hook per nested command. Its response is the read output."""
    if not isinstance(command, str) or not isinstance(output, str) or not cwd:
        return []
    # Consume a complete literal reader invocation. Shell control flow and embedded commands have
    # different execution semantics; their text alone cannot establish a read in the hook's cwd.
    if re.search(r'[$`\\\n\r;&|<>#]', command):
        return []
    try:
        words = shlex.split(command)
    except ValueError:
        return []
    # Keep each token's spelling alongside shlex's value. With escapes excluded above, this
    # retains whether its leading ~ was quoted without interpreting another token's contents.
    raw_words = re.findall(r'''(?:[^\s'"]+|'[^']*'|"[^"]*")+''', command)
    if not words or words[0] not in {prefix + reader for prefix in ('', '/bin/', '/usr/bin/')
                                     for reader in ('cat', 'head', 'sed')}:
        return []
    reader, operands = words[0].rsplit('/', 1)[-1], words[1:]
    if reader == 'head':
        if len(operands) >= 2 and operands[0] == '-n' and operands[1].isdigit():
            operands = operands[2:]
        elif operands and re.fullmatch(r'-[0-9]+', operands[0]):
            operands = operands[1:]
        else:
            return []
    elif reader == 'sed':
        if len(operands) < 2 or operands[0] != '-n' or not re.fullmatch(r'1,[0-9]+p', operands[1]):
            return []
        operands = operands[2:]
    if operands[:1] == ['--']:
        operands = operands[1:]
    if not operands or any(operand.startswith('-') for operand in operands):
        return []
    root = Path.home() / ".agents"
    names = []
    for operand, raw_operand in zip(operands, raw_words[-len(operands):]):
        # A shell expands only an unquoted leading ~. shlex removes quotes, so require the
        # unquoted prefix on this token before expanding; quoted ~ names a local file.
        if operand.startswith('~') and not raw_operand.startswith('~/'):
            continue
        raw_path = Path(cwd) / Path(operand).expanduser()
        path = Path(os.path.abspath(raw_path))
        if path.name != "SKILL.md":
            continue
        for plugin, parent in (("sk", root / "skills/sk"), ("sk-work", root / "work/sk-work"),
                               ("sk-work", root / "skills/sk-work")):
            name = path.parent.name
            if not re.fullmatch(r"[a-z0-9-]+", name):
                continue
            if path != parent / 'skills' / name / 'SKILL.md':
                continue
            try:
                canonical = (parent / "skills" / name / "SKILL.md").resolve(strict=True)
                # Resolve before collapsing ..: a symlink/.. follows its target's parent in the
                # actual reader, not the lexical parent that abspath would select.
                if raw_path.resolve(strict=True) != canonical or not canonical.is_relative_to(parent.resolve()):
                    continue
                with canonical.open(encoding="utf-8") as skill:
                    header = "".join(skill.readline(4096) for _ in range(3))
            except (OSError, RuntimeError, ValueError):
                continue
            if header.startswith(f"---\nname: {name}\n") and header in output:
                if _name(plugin, name) not in OLD_NAMES:
                    names.append(_name(plugin, name))
    return list(dict.fromkeys(names))


def invoked(tool_name, tool_input):
    """The skills a recorded tool event ran: a Skill call, a Read of a SKILL.md, or a shell reader of one."""
    tin = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Skill":
        s = str(tin.get("skill", "")).strip().lstrip("/")
        name = s if ":" in s else "sk:" + s
        return [name] if s and name not in OLD_NAMES else []
    if tool_name == "Read":
        m = PATH.search(str(tin.get("file_path", "")))
        return [_name(*m.groups())] if m and _name(*m.groups()) not in OLD_NAMES else []
    if tool_name in SHELLS:
        return [name for name in dict.fromkeys(_shell_reads(str(tin.get("command", tin.get("cmd", ""))))) if name not in OLD_NAMES]
    return []


def declined(tool_name, tool_input):
    """A tool-side decline explains a routing decision without recording a skill invocation."""
    if tool_name not in SHELLS or not isinstance(tool_input, dict):
        return []
    command = str(tool_input.get("command", tool_input.get("cmd", "")))
    if not _may_name(command, "decline"):
        return []
    try:
        words = shlex.split(command)
    except ValueError:
        return []
    if words and re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(words[0]).name):
        words = words[1:]
    if len(words) != 4 or words[1] != "decline":
        return []
    script, _, name, reason = words
    if script not in ("~/.agents/bin/skill_event.py", str(Path.home() / ".agents/bin/skill_event.py")):
        return []
    skill = name.lstrip("/")
    skill = OLD_NAMES.get(skill, skill)
    return [skill] if re.fullmatch(r"sk(?:-work)?:[a-z0-9-]+", skill) and reason.strip() else []


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Record a skill decision in tool context.")
    parser.add_argument("action", choices=["decline"])
    parser.add_argument("skill")
    parser.add_argument("reason")
    args = parser.parse_args()
    skill = args.skill.lstrip("/")
    if not re.fullmatch(r"sk(?:-work)?:[a-z0-9-]+", skill) or not args.reason.strip():
        parser.error("skill and reason are required")
    print(json.dumps({"skill": skill, "decision": "declined", "reason": args.reason}))
