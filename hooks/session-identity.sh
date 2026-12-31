#!/usr/bin/env bash
# SessionStart hook: inject the work/personal identity VALUES into context every session.
#
# Why: the tracked config is generic (so it can be public), but the concrete work/personal facts must
# stay IN CONTEXT or adherence drops — a fact the model has to go open a file to find gets under-used
# (verified: lost-in-the-middle + two-hop retrieval). This hook re-surfaces the overlay's values as a
# terse, high-signal block every session, so what the model SEES is unchanged. SSOT: the values live
# once in identity.local.json; the guard reads them for enforcement, this reads them for context.
#
# AGENT_IDENTITY_FILE overrides the path (tests).

ID_FILE="${AGENT_IDENTITY_FILE:-$HOME/.agents/identity.local.json}"
command -v jq >/dev/null 2>&1 || exit 0

emit() { jq -cn --arg c "$1" '{hookSpecificOutput:{hookEventName:"SessionStart",additionalContext:$c}}'; }

if [ ! -f "$ID_FILE" ]; then
  emit "No ~/.agents/identity.local.json yet. Copy identity.example.json to it and fill in your work/personal accounts, so the work/personal boundary guard and this context work."
  exit 0
fi

wo="$(jq -r '.workOrgMatch // ""' "$ID_FILE" 2>/dev/null)"
we="$(jq -r '.workEmail // ""' "$ID_FILE" 2>/dev/null)"
pe="$(jq -r '.personalEmail // ""' "$ID_FILE" 2>/dev/null)"
wp="$(jq -r '(.workCloudProjects // []) | join(", ")' "$ID_FILE" 2>/dev/null)"
pp="$(jq -r '.personalCloudProject // ""' "$ID_FILE" 2>/dev/null)"
# Accepted Claude logins for a work repo: workEmail plus the optional workClaudeLogins list.
accepted_logins="$(jq -r '([.workEmail // empty] + (.workClaudeLogins // [])) | unique | join(", ")' "$ID_FILE" 2>/dev/null)"

# A work repo on another Claude login spends the wrong subscription, and nothing else would say so.
account_warning=""
account_file="${CLAUDE_ACCOUNT_FILE:-$HOME/.claude.json}"
if [ -z "${CLAUDE_ACCOUNT_FILE:-}" ] && [ -n "${CLAUDE_CONFIG_DIR:-}" ]; then
  account_file="${CLAUDE_CONFIG_DIR}/.claude.json"
fi
CONFIG_BIN="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)/bin"
claude_identity="$(QUOTA_LOGIN_FILE="$account_file" /usr/bin/python3 -c 'import sys,json; sys.path.insert(0,sys.argv[1]); import quota_resume as q; key=q.login_key(""); print(json.dumps({"account":key["account"],"plan":q.login_label(key) if q.split_login(key["account"],q.login_folder()) else ""}))' "$CONFIG_BIN" 2>/dev/null)"
claude_email="$(printf '%s' "$claude_identity" | jq -r '.account // ""')"
claude_plan="$(printf '%s' "$claude_identity" | jq -r '.plan // ""')"
plan_note=""
if [ -n "$claude_plan" ]; then
  plan_note=" Claude plan here: ${claude_plan}."
fi
# The repo's profile and class come from bin/boundaries.py, the one owner of that test (with no `profiles`
# key a work repo is still the one whose origin contains workOrgMatch). No answer means no warning, as before.
BOUNDARIES_PY="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)/bin/boundaries.py"
profile_line="$(AGENT_IDENTITY_FILE="$ID_FILE" /usr/bin/python3 "$BOUNDARIES_PY" which --cwd "$PWD" 2>/dev/null || true)"
profile_class="$(printf '%s' "$profile_line" | cut -f3)"
login_ok="$(jq -r --arg e "$claude_email" '(([.workEmail // empty] + (.workClaudeLogins // [])) | index($e)) != null' "$ID_FILE" 2>/dev/null)"
if [ -n "$we" ] && [ -n "$claude_email" ] && [ "$login_ok" != "true" ] && [ "$profile_class" = "work" ]; then
  account_warning=" WRONG CLAUDE LOGIN: this is a work repo and Claude is signed in as ${claude_email}, not one of the accepted work logins (${accepted_logins}). This login is not a work login: that spends the wrong plan. A running chat keeps the login it started with, so only a new chat after his switch changes it."
fi

# With profiles declared, name the one this repo resolves to, so the model knows whose routes and logins apply.
profile_note=""
if [ -n "$profile_line" ] && [ "$(jq -r '(.profiles // {}) | length' "$ID_FILE" 2>/dev/null)" != "0" ]; then
  profile_note=" Profile here: $(printf '%s' "$profile_line" | cut -f2) ($(printf '%s' "$profile_line" | cut -f1), ${profile_class} class); use only its connector routes, cloud projects and logins."
fi

# On a machine that others use too: what no agent there touches. The sentence stays private, in that machine's own overlay.
off="$(jq -r '.offLimits // ""' "$ID_FILE" 2>/dev/null)"
[ -z "$off" ] || off=" OFF LIMITS on this machine, with sudo too: ${off} A task that seems to need one of these stops there and goes to your lead."

emit "Work/personal boundary (your identity overlay): WORK = ${we:-?}, work Claude logins [${accepted_logins:-?}] (connectors on any of them serve work tasks), cloud projects [${wp:-?}], git-origin match '${wo:-?}'. PERSONAL = ${pe:-?}, cloud project ${pp:-?}. Never cross work and personal resources; the guard enforces it, but keep them apart proactively.${profile_note}${account_warning}${plan_note}${off}"
