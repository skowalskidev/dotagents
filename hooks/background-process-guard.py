#!/usr/bin/env python3
"""
Deny installing a PERSISTENT background process without asking.

rules/process.md: "Never install a persistent background process (login item, LaunchAgent/
LaunchDaemon, cron, always-on watcher) without asking first." An idle daemon burning a core, or a
login item pointing at a deleted script, is exactly the residue that rule exists to prevent — and it
is the kind of change Claude makes reaching for "keep it running", not something you asked for.

WHAT IT BLOCKS (the install/enable verbs only — listing and removing stay allowed):
  - crontab installing a table (crontab <file>, crontab -, crontab -e); `crontab -l` passes.
  - launchctl load / bootstrap / enable / kickstart / start.
  - systemctl [--user] enable / start.
  - writing a plist into ~/Library/LaunchAgents or /Library/LaunchDaemons.

SANCTIONED: the one persistent job Simon asked for in his own words, the nightly config learning
(bin/nightly_learning.py, LaunchAgent com.agents.nightly-learning; Simon 2026-12-08: "from now on, I want
... a nightly self-improvement of the config"). `nightly_learning.py install` writes its plist from the
tracked template and loads it; that command passes. A launchctl load/enable/kickstart segment naming the
label passes only while the plist on disk equals the template byte for byte, so a hand-edited plist under
the sanctioned name is still denied. Writing a plist by shell stays denied for every label.
The second sanctioned job is the hourly cleanup timer on a Linux agent box (bin/session-reaper.py install-timer,
systemd user unit agents-session-reaper.timer, written from the tracked template; Simon 2026-12-10:
"/sk:meta-cleanup-worktrees on this machine and remote server, and I asked you to do it automatically but you
haven't"). Its exact installer passes, run directly or as the whole command of one `ssh <alias>`; a hand-typed
`systemctl --user enable` stays denied.

ONE-SHOT, NOT PERSISTENT: bin/quota_resume.py arms a single self-removing resume timer at a usage-limit reset
(Simon 2026-12-11: "recover gracefully from claude quota ends ... pick up gracefully after the reset"). It writes
and loads com.agents.quota-resume from Python, never from an agent's Bash line, and removes it after the resume;
on Linux it is a systemd-run transient timer that vanishes once fired. This guard's patterns are unchanged.

Override: AGENT_ALLOW_DAEMON=1 in the ENVIRONMENT the Claude session was started with, which only
the user sets. A `AGENT_ALLOW_DAEMON=1 ...` prefix inside the command does NOT pass: the agent types
the command, so an inline prefix would let it approve its own gated install (rules/self-healing-config.md
§ Safeguard changes). Fails OPEN on anything malformed — a guard that breaks the session gets switched off.
"""

import json
import os
import re
import sys

# Each pattern is an INSTALL/ENABLE action. Deliberately not matching list/status/remove verbs.
PATTERNS = [
    (re.compile(r"\bcrontab\b(?!\s+-l\b)(?:\s+-|\s+\S)"),
     "installs a crontab (persistent scheduled job)"),
    (re.compile(r"\blaunchctl\s+(?:load|bootstrap|enable|kickstart|start)\b"),
     "loads a launchd service (persistent background process)"),
    (re.compile(r"\bsystemctl\s+(?:--user\s+)?(?:enable|start)\b"),
     "enables a systemd unit (persistent background process)"),
    (re.compile(r"(?:>|>>|\bcp\b|\bmv\b|\btee\b|\bln\b|\binstall\b|\bcat\b)[^\n]*Library/Launch(?:Agents|Daemons)"),
     "writes a plist into a LaunchAgents/LaunchDaemons directory"),
    (re.compile(r"\bnightly_learning\.py\s+install\b"),
     "installs the nightly learning LaunchAgent (persistent scheduled job)"),
    (re.compile(r"\bsession-reaper\.py\s+install-timer\b"),
     "installs the session reaper's systemd timer (persistent scheduled job)"),
]

SANCTIONED_LABEL = "com.agents.nightly-learning"
SANCTIONED_INSTALLER = re.compile(r"^\s*(?:/usr/bin/)?(?:python3?\s+)?\S*\.agents/bin/nightly_learning\.py\s+install\s*$")
SANCTIONED_TIMER = re.compile(r"^\s*(?:ssh\s+(?:-o\s+\S+\s+)*[\w.@-]+\s+['\"]?)?(?:/usr/bin/)?(?:python3?\s+)?"
                              r"\S*\.agents/bin/session-reaper\.py\s+install-timer['\"]?\s*$")
SANCTIONED_LAUNCHCTL = re.compile(r"^\s*launchctl\s+(?:bootstrap|enable|kickstart)\b")
SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\||\n")


def _template_matches() -> bool:
    """True when the installed nightly plist equals the tracked template (bin/nightly_learning.py)."""
    try:
        import importlib.util
        bin_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin")
        spec = importlib.util.spec_from_file_location("_nightly_learning", os.path.join(bin_dir, "nightly_learning.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.PLIST.read_text() == mod.plist_text()
    except Exception:  # noqa: BLE001
        return False


def sanctioned(segment: str) -> bool:
    """The nightly learning job Simon asked for: its tracked installer, or launchctl on its exact label
    while the installed plist is the tracked template."""
    if SANCTIONED_INSTALLER.search(segment) or SANCTIONED_TIMER.search(segment):
        return True
    return bool(SANCTIONED_LAUNCHCTL.search(segment)) and SANCTIONED_LABEL in segment and _template_matches()


def blocked(command: str) -> str:
    """The reason the first non-sanctioned install segment is blocked, or ''."""
    for segment in SEGMENT_SPLIT.split(command):
        for rx, what in PATTERNS:
            if rx.search(segment) and not sanctioned(segment):
                return what
    return ""


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0

    if payload.get("tool_name") != "Bash":
        return 0
    command = payload.get("tool_input", {}).get("command", "")
    if not isinstance(command, str):
        return 0
    if os.environ.get("AGENT_ALLOW_DAEMON") == "1":
        return 0

    what = blocked(command)
    if what:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"Blocked: this {what}. rules/process.md forbids installing a persistent "
                    "background process without asking the user first, and prefers on-demand / "
                    "event-driven over always-on.\n"
                    "Ask the user first, with what it would run and why. If they asked for this "
                    "specific persistent process, they run the command in their own terminal or "
                    "start the session with AGENT_ALLOW_DAEMON=1 in its environment; an inline "
                    "AGENT_ALLOW_DAEMON=1 prefix in the command is not accepted. Remove it AND its "
                    "registration when the task is done, unless they asked for it to stay installed."
                ),
            }
        }))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
