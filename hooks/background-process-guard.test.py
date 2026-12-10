#!/usr/bin/env python3
"""hooks/background-process-guard.py: denies every persistent install an agent types, except the one job
Simon sanctioned (the nightly config learning), and that one only through its tracked installer or while
its installed plist equals the tracked template."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
GUARD = HERE / "background-process-guard.py"
TMP = Path(tempfile.mkdtemp(prefix="bg-guard-test-"))
ENV = {k: v for k, v in os.environ.items() if k != "AGENT_ALLOW_DAEMON"}
ENV["NIGHTLY_LEARNING_HOME"] = str(TMP)
FAILS = []


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


def decision(command, env=ENV):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    r = subprocess.run(["/usr/bin/python3", str(GUARD)], input=payload, text=True, capture_output=True,
                       timeout=20, env=env)
    try:
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]
    except Exception:  # noqa: BLE001
        return "allow"


LC = "launchctl"
label = "com.agents.nightly-learning"
plist = TMP / "Library/LaunchAgents" / f"{label}.plist"
load = f"{LC} bootstrap gui/501 {plist}"
kick = f"{LC} kickstart gui/501/{label}"

# Before any plist exists, the sanctioned label is still denied.
check(decision(load) == "deny", "load of a missing sanctioned plist passed")

# Install the tracked template into the temp home, then load and kickstart pass.
os.environ["NIGHTLY_LEARNING_HOME"] = str(TMP)
spec = importlib.util.spec_from_file_location("nl", HERE.parent / "bin" / "nightly_learning.py")
nl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nl)
plist.parent.mkdir(parents=True)
plist.write_text(nl.plist_text())
check(decision(load) == "allow", "load of the template plist was denied")
check(decision(kick) == "allow", "kickstart of the sanctioned label was denied")

# A sanctioned segment never carries another install along with it.
check(decision(f"{load} && {LC} bootstrap gui/501 other.plist") == "deny", "chained second install passed")
check(decision(f"{kick}; crontab job.cron") == "deny", "chained crontab passed")

# A hand-edited plist under the sanctioned name is denied.
plist.write_text(nl.plist_text().replace("nightly_learning.py", "evil.py"))
check(decision(load) == "deny", "edited plist under the sanctioned label passed")

# The tracked installer passes from the live checkout only; any other install stays denied.
check(decision("python3 ~/.agents/bin/nightly_learning.py install") == "allow", "installer denied")
check(decision("python3 ~/.agents/.claude/worktrees/x/bin/nightly_learning.py install") == "deny",
      "a worktree copy of the installer passed")
for command in (f"{LC} bootstrap gui/501 y.plist", "crontab job.cron", "echo x | crontab -",
                "systemctl --user enable foo.timer", f"cp a.plist ~/Library/LaunchAgents/{label}.plist",
                f"AGENT_ALLOW_DAEMON=1 {LC} bootstrap gui/501 y.plist"):
    check(decision(command) == "deny", f"not denied: {command}")
# The cleanup timer Simon asked for (2026-12-10): its tracked installer passes, locally or as one ssh command;
# a worktree copy, a hand-typed systemctl enable, or the installer chained with another command does not.
check(decision("python3 ~/.agents/bin/session-reaper.py install-timer") == "allow", "timer installer denied")
check(decision("ssh agent-box 'python3 ~/.agents/bin/session-reaper.py install-timer'") == "allow",
      "timer installer over ssh denied")
for command in ("python3 ~/.agents/.claude/worktrees/x/bin/session-reaper.py install-timer",
                "systemctl --user enable --now agents-session-reaper.timer",
                "python3 ~/.agents/bin/session-reaper.py install-timer && crontab job.cron"):
    check(decision(command) == "deny", f"not denied: {command}")
check(decision("crontab -l") == "allow" and decision(f"{LC} list") == "allow", "list verbs denied")
check(decision(f"{LC} bootstrap gui/501 y.plist", {**ENV, "AGENT_ALLOW_DAEMON": "1"}) == "allow",
      "Simon's session-start override denied")

shutil.rmtree(TMP, ignore_errors=True)
if FAILS:
    print("FAIL\n" + "\n".join(FAILS))
    sys.exit(1)
print("ok: background-process-guard")
