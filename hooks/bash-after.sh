#!/bin/bash
# The one PostToolUse hook for Bash: the after-command checks of contracts/bash_after.json, run by hooks/bash-guards.sh from
# one start. A file of its own, so that the event log counts these runs apart from the guards before a command.
# The way back, on this machine and for every running session:   touch ~/.config/agents/bash-after-apart
exec "${0%/*}/bash-guards.sh" after
