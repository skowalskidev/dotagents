#!/bin/sh
# MessageDisplay hook: a bare PR number or ticket in a reply is shown with its link. Never refuses, never adds a turn.
# Claude Code waits for this before it shows each batch of lines, so Python starts only for a batch that holds a
# reference or a code fence; workers' replies are read by agents and are skipped.
[ -z "$AGENT_DELEGATED_WORKER" ] || exit 0
batch=$(cat)
text=${batch#*'"delta":'}  # only the shown text decides: ids and paths beside it hold digits too
text=${text%%'","'*}
text=${text%%'", "'*}
case $text in
  *'#'[0-9]*|*[A-Z]-[0-9]*|*'```'*|*'~~~'*|*'`'[a-z]*[0-9][0-9][0-9]*) ;;
  *) exit 0 ;;
esac
printf '%s' "$batch" | exec python3 "${0%/*}/link-display.py"
