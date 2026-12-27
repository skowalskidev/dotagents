#!/usr/bin/env bash
# SessionStart hook: load automatic repair policy and report config state for owned resumption.
# Runs on session start and can re-fire mid-session (a resume, /clear or compaction re-runs SessionStart),
# event-driven, NO daemon. Fast — local git only. A rate-limited
# fetch (at most once / 10 min, 6 s cap, in bin/settings_split.py) keeps the remote-tracking ref fresh for
# multi-machine use; it adds at most 6 s to a session start and is not an always-on process.
SECONDS=0  # the budget for the slow reads below is counted from here
REPO="$HOME/.agents"

[ -d "$REPO/.git" ] || exit 0
# A delegated worker (AGENT_DELEGATED_WORKER=1) returns results to its supervisor, which owns config repair,
# landing and every line meant for Simon. Measured 2026-12-18: a worker given this block wrote Simon's DEPS
# question into a "Reply OK" answer (about 350 output tokens instead of 4, 6.0 s instead of 2.6 s per turn).
[ "${AGENT_DELEGATED_WORKER:-}" = "1" ] && exit 0

# Slow reads run side by side under ONE budget counted from the hook's first line. In line, one after another,
# they took 40 s on 2026-12-24 (two branch reads start several processes for each of 50 unlanded branches), so the
# 10 s hook cap killed 35 starts in a day and each lost every line below. A read still running past the budget
# shows its last finished result, marked with its time, and finishes for the next start.
# 5 s and not 6: on 26 and 27 Dec 2026 the 4 starts of 46 that waited for an update took 6 s, where at most 5 were promised.
READS="$REPO/state/session-start"
START_BUDGET_S="${AGENT_START_BUDGET_S:-5}"
# The reads that only inform get half of it; the update of this checkout keeps it all. On a busy Mac each start used the
# whole budget for lines it then showed from the last result anyway (2026-12-26: 6.1 s of waiting at every start).
INFORM_BUDGET_S="${AGENT_START_BUDGET_S:-3}"
mkdir -p "$READS" 2>/dev/null
find "$READS" -name 'subscriptions.txt.*' -mmin +60 -delete 2>/dev/null  # left by a check that was killed
find "$READS" -name '*.lock' -mmin +10 -exec rmdir {} + 2>/dev/null  # left by a read that was killed
# start_read NAME COMMAND...: the lock marks a running read, so starts close together share one.
start_read() {
  local name="$1"; shift
  mkdir "$READS/$name.lock" 2>/dev/null || return 0
  ( "$@" >"$READS/$name.new"; mv -f "$READS/$name.new" "$READS/$name.txt"; rmdir "$READS/$name.lock" ) </dev/null >/dev/null 2>&1 &
}
wait_reads() {
  local name budget
  for name in "$@"; do
    budget="$INFORM_BUDGET_S"; [ "$name" != activate ] || budget="$START_BUDGET_S"
    while [ -d "$READS/$name.lock" ] && [ "$SECONDS" -lt "$budget" ]; do sleep 0.1; done
  done
}
# last_read NAME [FILTER]: the newest finished result, marked when this start's own read is still running.
last_read() {
  local out
  [ -f "$READS/$1.txt" ] || return 0
  out="$("${2:-cat}" <"$READS/$1.txt" 2>/dev/null)"
  [ -n "$out" ] || return 0
  printf '%s\n' "$out"
  [ ! -d "$READS/$1.lock" ] || echo "(read at $(date -r "$READS/$1.txt" +%H:%M); this start's read is still running)"
}
look_read() { bash "$REPO/bin/agents-link.sh" herdr-theme-status 2>&1; }
landable_read() { python3 "$REPO/bin/config_branches.py" --root "$REPO" landable 2>/dev/null; }
waiting_read() { python3 "$REPO/bin/config_land_queue.py" --root "$REPO" waiting --minutes 60 2>/dev/null; }
adoptable_read() { python3 "$REPO/bin/config_branches.py" --root "$REPO" adoptable 2>/dev/null; }
health_read() { /usr/bin/python3 "$REPO/bin/config_health.py" session-line 2>&1; }
supervisor_read() { /usr/bin/python3 "$REPO/bin/supervisor.py" session-line 2>/dev/null; }
# Link drift: the files Claude Code reads in ~/.claude are links into this repo (bin/agents-link.sh).
# Repair quietly (one lstat per link); report only what it had to fix.
# Blockers next: move tool-written settings keys to the untracked machine file, then fast-forward live
# main and repair links (bin/settings_split.py). Its lines name each move and any blocker left.
activate_read() {
  local out
  out="$(bash "$REPO/bin/agents-link.sh" repair 2>&1)"
  [ -n "$out" ] && printf 'LINKS REPAIRED (bin/agents-link.sh):\n%s\n\n' "$out"
  out="$(python3 "$REPO/bin/settings_split.py" session-start --no-fetch --links-done --repo "$REPO" 2>&1)"
  [ -n "$out" ] && printf '%s\n' "CONFIG ACTIVATION (bin/settings_split.py; a BLOCKER line is fixed first, before any other config work,
by this session: rules/config-repo.md):
$out"
}
# Under the budget too: in line these two took 3.3 s on a quiet machine, and on a busy one they passed the 10 s cap by
# themselves (23 starts killed on 2026-12-24, after the reads below already had their budget).
start_read activate activate_read
# With commits to bring in, the reads below wait for it: none starts on half-replaced files.
[ "$(git -C "$REPO" rev-list --count HEAD..@{upstream} 2>/dev/null || echo 0)" = 0 ] || wait_reads activate
# Theme: home edits are captured and committed locally; startup never publishes them.
# Detached, because a sync retakes the preview in a throwaway Herdr window (seconds). The log lives
# outside the repo so a sync never leaves the checkout dirty.
synclog="${XDG_STATE_HOME:-$HOME/.local/state}/agents"
[ -d "$HOME/.config/herdr-app" ] && mkdir -p "$synclog" \
  && ( bash "$REPO/bin/agents-link.sh" herdr-theme-sync >>"$synclog/herdr-theme-sync.log" 2>&1 & )

# Network and CLI reads run in the background so they never hold the 10 s hook cap: the fetch (at most once
# per 10 min, 6 s cap) and the two subscription status reads (8 s cap each) used to run in line, one after
# another, and the hook timed out in 270 of this month's session starts (config-events, 2026-12-18). The fetch
# refreshes origin/main for the next start; this one fast-forwards to the last fetched ref.

( python3 "$REPO/bin/settings_split.py" fetch --repo "$REPO" & ) </dev/null >/dev/null 2>&1
( python3 "$REPO/bin/settings_split.py" send-settings & ) </dev/null >/dev/null 2>&1  # a machine with older project settings

# A change /sk:agent-config-update drafted and has not landed. The branch is the record, so naming
# it at every session start keeps unfinished owned repairs visible.
pending="$(git -C "$REPO" for-each-ref --no-merged origin/main \
  --format='  %(refname:short) (%(committerdate:relative)): %(contents:subject)' \
  'refs/heads/config-update/' 2>/dev/null)"

# A branch that landed since a read finished is dropped from it: `pending` is read fresh at every start.
only_pending() {
  local line
  while IFS= read -r line; do
    case "$pending" in *"  ${line%%$'\t'*} ("*) printf '%s\n' "$line" ;; esac
  done
}
# Broken config parts (KPIS.md: config parts broken past 24 h = 0): hooks and MCP servers that cannot start or
# crash without blocking, failed scheduled jobs, a silent nightly run. Empty when healthy.
start_read health health_read
start_read look look_read
# The supervisor's KPI (KPIS.md: stale items older than 1 h = 0): one line when its last pass missed it or no pass
# ran for 3 h. Reads its kpi.json only; no ps or lsof at session start.
start_read supervisor supervisor_read
if [ -n "$pending" ]; then
  start_read landable landable_read
  start_read waiting waiting_read
  start_read adoptable adoptable_read
fi
# Nightly config learning (bin/nightly_learning.py): the newest morning summary once, a LEARNING LAG
# alarm past the KPIS.md lag SLO (2 days or 50 pending), or a stale-run warning. Relay it to Simon as one line in the
# first reply. Read in line, never from a last result: it marks its summary as shown.
nightly="$(/usr/bin/python3 "$REPO/bin/nightly_learning.py" session-line 2>/dev/null)"
# What an app he removed left, what of it moved and until when, and apps that vanished (bin/app_leftovers.py). In line
# for the same reason: it marks each line as told.
apps="$(/usr/bin/python3 "$REPO/bin/app_leftovers.py" session-line 2>/dev/null)"
# A project on a Node version whose support ends soon (bin/deps_update.py): told once, so in line too.
node_hint=""
project="${CLAUDE_PROJECT_DIR:-$PWD}"
if [ -f "$project/.nvmrc" ] || [ -f "$project/.node-version" ]; then
  node_hint="$(/usr/bin/python3 "$REPO/bin/deps_update.py" project-line "$project" 2>/dev/null)"
fi
wait_reads activate
# After the fast-forward above, so a commit it just activated is not reported as missing. Without the index lock, which a
# fast-forward still running past the budget needs, and without the results the reads above just wrote.
status="$(git --no-optional-locks -C "$REPO" status --porcelain -- . ':(exclude)state/session-start' 2>/dev/null)"
ahead="$(git -C "$REPO" rev-list --count @{upstream}..HEAD 2>/dev/null || echo 0)"
behind="$(git -C "$REPO" rev-list --count HEAD..@{upstream} 2>/dev/null || echo 0)"
wait_reads look health supervisor landable waiting adoptable
activation="$(last_read activate)"
supervisor="$(last_read supervisor)"

out_of_sync=0
{ [ -n "$status" ] || [ "${ahead:-0}" -gt 0 ] || [ "${behind:-0}" -gt 0 ]; } && out_of_sync=1

# Even a clean checkout needs the automatic session lifecycle; this hook does not perform repairs.
msg="CONFIG SELF-REPAIR: apply rules/self-healing-config.md at the session's end, in the end-of-session learning, without a manual skill invocation; never during a task: route around a config defect blocking this task and queue its repair for the session's end (rules/self-healing-config.md). Then repair evidence-backed own-config issues, validate, sync and clean up under standing authorization. Reconcile ownership before resuming pending work; preserve unrelated WIP and report concrete blockers. Do not ask again to commit or merge an in-scope repair."
# Claude Code keeps only the first 2,000 characters of a hook text over 10,000 (code.claude.com/docs/en/hooks) and
# saves the rest to a file. 50 unlanded branches pass that alone, so this block goes last, after every alert.
repo=""
if [ "$out_of_sync" -eq 1 ]; then
  repo="NOTE: your ~/.agents config repo (your config source of truth, a public GitHub repo) is OUT OF SYNC with GitHub."
  [ -n "$status" ] && repo="${repo}
Uncommitted changes:
${status}"
  [ "${ahead:-0}" -gt 0 ] && repo="${repo}
${ahead} local commit(s) not yet pushed."
  [ "${behind:-0}" -gt 0 ] && repo="${repo}
${behind} commit(s) on GitHub not activated — inspect ownership and checkout state before safe activation"
  repo="${repo}
Resume owned authorized repairs via /sk:agent-config-sync after validation and secret scanning. Never stage unrelated changes."
fi
if [ -n "$pending" ]; then
  [ -n "$repo" ] && repo="${repo}

"
  repo="${repo}NOTE: config change(s) drafted by /sk:agent-config-update are NOT on main yet:
${pending}
Land each LANDABLE one below now, at this turn boundary, oldest first and one at a time (references/git-pr-deploy.md § Land each finished unit on its own); preserve active, superseded or blocked work until its disposition is established. Do not present a generic land-or-drop question."
  landable="$(last_read landable only_pending)"
  [ -n "$landable" ] && repo="${repo}

LANDABLE (finished: last commit over 10 min old, clean worktree, no lander or process working in it):
${landable}
Land each: \`/usr/bin/python3 ~/.agents/bin/config-land-check.py --root <worktree> --diff\`, read it, then \`python3 ~/.agents/bin/config_land_queue.py --root <worktree> enqueue --reviewed <sha256>\` and move on: the one marshal lands it."
  waiting="$(last_read waiting only_pending)"
  [ -n "$waiting" ] && repo="${repo}

WARNING: LANDING LAG (finished config branches waiting over 1 h; KPIS.md SLO: landed within 30 min):
${waiting}
\`python3 ~/.agents/bin/config_land_queue.py status\` shows the marshal. Not queued: review its --diff and enqueue it. Queued with no marshal running: \`python3 ~/.agents/bin/config_land_queue.py kick\`. Blocked: fix the named failure in its worktree, then enqueue again."
  adopt="$(last_read adoptable only_pending)"
  if [ -n "$adopt" ]; then
    repo="${repo}

ADOPTABLE (no live owner, idle past the adoption window; adopting is standing self-healing authority):
${adopt}
At the first turn boundary of the next config-touching session: \`python3 ~/.agents/bin/config_branches.py adopt <branch>\`, merge origin/main into it (never rebase), keep both sides' intent, then land it with bin/config-land-check.py. If a landed change already replaces it, run \`config_branches.py supersede <branch> \"<evidence>\"\`. Never drop it silently."
  fi
fi
look_status="$(last_read look)"
[ -n "$look_status" ] && msg="${msg}

LOCAL LOOK (publication is held):
${look_status}"
# Subscription logins: one line per CLI that lost its subscription (logged out, expired or API-key
# billing), from bin/agent_runtime.py subscriptions; silent when both are signed in. The check refreshes
# in the background and this start shows the last finished one, so a lost login shows one start late at most.
subs_cache="$REPO/state/session-start/subscriptions.txt"
subs="$(cat "$subs_cache" 2>/dev/null)"
mkdir -p "$(dirname "$subs_cache")" 2>/dev/null \
  && ( { "$REPO/bin/agent_runtime.py" subscriptions >"$subs_cache.$$" 2>/dev/null \
         && mv -f "$subs_cache.$$" "$subs_cache"; rm -f "$subs_cache.$$"; } & ) </dev/null >/dev/null 2>&1
[ -n "$subs" ] && msg="${msg}

SUBSCRIPTION LOGIN LOST (tell Simon in your first reply, with the fix line):
${subs}"
[ -n "$nightly" ] && msg="${msg}

${nightly}
(Give Simon this as one line in your first reply.)"
[ -n "$node_hint" ] && msg="${msg}

${node_hint}"
[ -n "$apps" ] && msg="${msg}

APP LEFTOVERS (give Simon each as one line in your first reply; never edit these files yourself. On his yes to a cleanup, add the app's removedApps row: references/dev-server-hygiene.md § Track what you started):
${apps}"
health="$(last_read health)"
[ -n "$health" ] && msg="${msg}

${health}"
[ -n "$supervisor" ] && msg="${msg}

${supervisor}"
[ -n "$activation" ] && msg="${msg}

${activation}"
[ -n "$repo" ] && msg="${msg}

${repo}"

# How long this start waited, one row, in the background: the wait grew from 1 to 3 s with nobody seeing it (2026-12-26).
( python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import orchestrator_log as log; log.signal("session-start", seconds=int(sys.argv[2]))' \
    "$REPO/bin" "$SECONDS" & ) </dev/null >/dev/null 2>&1

if command -v jq >/dev/null 2>&1; then
  jq -cn --arg c "$msg" '{hookSpecificOutput:{hookEventName:"SessionStart",additionalContext:$c}}'
else
  printf '%s\n' "$msg"
fi
exit 0
