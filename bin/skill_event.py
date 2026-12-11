#!/usr/bin/env python3
"""The one definition of "a skill ran", for both hosts: Claude's Skill tool call, or a read of the skill's
canonical SKILL.md (Codex has no Skill tool, so rules/skills-workflow.md has it read the file and follow it).

Every check that asks whether a skill ran reads this: bin/agent_runtime.py maps a Codex shell read to the
Skill event hooks/intent-ledger.sh receipts, bin/routing_check.py and bin/skill_match.py read transcripts.
Only a recorded tool event counts, never text an agent typed: a shell command counts only when a reader
(cat, sed without -i, head, ...) opens the SKILL.md, so `echo .../SKILL.md` or a hand-written receipt line
records nothing.

  invoked(tool_name, tool_input) -> ["sk:<name>", ...]   the skills that tool event ran, in order, no repeats
"""
# mainstream: Python stdlib shlex (CPython standard library, ships with every Python), https://docs.python.org/3/library/shlex.html
import re
import shlex

PATH = re.compile(r"(?:skills|work)/(sk|sk-work)/skills/([a-z0-9-]+)/SKILL\.md")  # sk-work lives in work/
READERS = {"cat", "sed", "head", "tail", "nl", "less", "more", "bat", "awk"}
SHELLS = {"Bash", "exec_command"}
SPLIT = re.compile(r"&&|\|\||[;|&\n]")


def _name(plugin, name):
    return plugin + ":" + name


def _shell_reads(command):
    out = []
    for seg in SPLIT.split(command or ""):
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


def invoked(tool_name, tool_input):
    """The skills a recorded tool event ran: a Skill call, a Read of a SKILL.md, or a shell reader of one."""
    tin = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Skill":
        s = str(tin.get("skill", "")).strip().lstrip("/")
        return [s if ":" in s else "sk:" + s] if s else []
    if tool_name == "Read":
        m = PATH.search(str(tin.get("file_path", "")))
        return [_name(*m.groups())] if m else []
    if tool_name in SHELLS:
        return list(dict.fromkeys(_shell_reads(str(tin.get("command", tin.get("cmd", ""))))))
    return []
