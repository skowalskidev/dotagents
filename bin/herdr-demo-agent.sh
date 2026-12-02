#!/usr/bin/env bash
# A stand-in coding agent for the workspace preview: reports its status to Herdr (OSC 7501) and shows a
# short, neutral session. Usage: herdr-demo-agent.sh <working|idle|done> [transcript]
cd "$HOME"   # the pane header shows "~", nothing private
state="${1:-idle}"; e=$'\e'; r="$e[0m"; d="$e[90m"
printf '%s]7501;state=%s:app=claude-code\a' "$e" "$state"
sleep 1.5
if [ "${2:-}" = transcript ]; then
  printf '\n%s>%s Plan tonight'"'"'s observing session and check the star chart build\n\n' "$e[38;5;245m" "$r"
  printf '%s●%s I'"'"'ll check the chart build first, then draft the plan.\n\n' "$e[37m" "$r"
  printf '%s●%s %sBash%s(npm test -- star-chart)\n' "$e[32m" "$r" "$e[1m" "$r"
  printf '  %s⎿%s  %s✓%s 24 passed  %s!%s 1 skipped %s(2.1s)%s\n\n' "$d" "$r" "$e[32m" "$r" "$e[33m" "$r" "$d" "$r"
  printf '%s●%s %sRead%s(src/sky.ts)\n' "$e[32m" "$r" "$e[1m" "$r"
  printf '  %s⎿%s  Read 48 lines\n\n' "$d" "$r"
  printf '%s●%s Tonight'"'"'s plan:\n' "$e[37m" "$r"
  printf '  1. %sMoonrise%s at 23:40, so start with deep-sky targets before it.\n' "$e[36m" "$r"
  printf '  2. Orion Nebula and the Pleiades while the sky is darkest.\n'
  printf '  3. Jupiter after midnight, %smagnitude -2.4%s.\n\n' "$e[33m" "$r"
  printf '  Handed the chart export to %sStar chart%s; it reports back when done.\n\n' "$e[35m" "$r"
  printf '%s✻ Waiting for Star chart…%s %s(esc to interrupt)%s\n\n' "$e[38;5;216m" "$r" "$d" "$r"
  printf '%s────────────────────────────────────────────────────────────%s\n' "$d" "$r"
  printf '%s>%s \n' "$e[38;5;245m" "$r"
  printf '%s────────────────────────────────────────────────────────────%s\n' "$d" "$r"
fi
exec sleep 3600
