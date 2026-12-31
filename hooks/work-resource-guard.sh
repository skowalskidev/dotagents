#!/usr/bin/env bash
# work-resource-guard.sh
# PreToolUse hook enforcing WORK <-> PERSONAL resource isolation (both directions), and isolation between
# profiles (one per company or client, plus your own; bin/boundaries.py owns which profile a repo is).
# Work repo == the repo's profile has class work (with no `profiles` key in identity.local.json: the git
# origin contains "workOrgMatch", exactly as before).
#   * PROFILES       : an MCP server declared only in another profile's registry root is denied (the
#                      registry's `session` boundary: a profile's own root, else its class root), and a
#                      cloud project another profile lists under `cloudProjects` is denied with firebase/gcloud.
#                      A profile with no root and no cloudProjects declares nothing, so nothing new is denied.
#   * WORK repos     : block PERSONAL resources (your personal cloud project,
#                      personal secrets, ~/.config/personal-keys.env, direct personal Gemini API).
#   * PERSONAL repos : block WORK resources (your work email account; your work cloud projects; and firebase
#                      commands while the CLI's active account is the work one).
#   * MODEL APIs     : the pal MCP passes only inside its declared boundary (the connector registry);
#                      shell calls to model-API hosts are denied everywhere.
# git/gh and gstack's Claude review are allowed everywhere.
#
# The work/personal VALUES this guard compares against live in an untracked overlay,
# ~/.agents/identity.local.json (copy identity.example.json and fill in your accounts). Only the
# literals are read from the file; all logic and messages stay here. An empty/absent value makes the
# one rule that needs it no-op (fail open) rather than match everything.

PY=/usr/bin/python3
input="$(cat)"

# One jq start reads both; Python only where jq is missing or the payload is no JSON.
meta="$(printf '%s' "$input" | jq -r '((.tool_name // "") | tostring), ((.tool_input // {} | .command // "") | tostring)' 2>/dev/null)" || meta=""
[ -n "$meta" ] || meta="$(printf '%s' "$input" | "$PY" -c 'import sys,json
try: d=json.load(sys.stdin)
except Exception: d={}
ti=d.get("tool_input",{}) or {}
print(d.get("tool_name","") or "")
print(ti.get("command","") or "")' 2>/dev/null)"
tool="${meta%%$'\n'*}"
case "$meta" in *$'\n'*) cmd="${meta#*$'\n'}" ;; *) cmd="" ;; esac

# AGENT_IDENTITY_FILE overrides the path (used by the test to drive off a fixture overlay).
ID_FILE="${AGENT_IDENTITY_FILE:-$HOME/.agents/identity.local.json}"
# Every Bash rule below needs one of these texts in the command (any case) or the personal project's name. Without one no rule can
# match, so a plain command ends here, before anything else starts (31 Dec 2026: 13 programs for each `ls`).
if [ "$tool" = "Bash" ]; then
  ids=""; { IFS= read -rd '' ids < "$ID_FILE"; } 2>/dev/null
  own='"personalCloudProject"[[:space:]]*:[[:space:]]*"([^"\\]*)"' project="" more=0
  case "$ids" in
    *personalCloudProject*personalCloudProject*) more=1 ;;
    *personalCloudProject*) if [[ "$ids" =~ $own ]]; then project="${BASH_REMATCH[1]}"; else more=1; fi ;;  # else jq reads it below
  esac
  shopt -s nocasematch
  case "$cmd" in
    *firebase*|*gcloud*|*aws*|*gh*|*npx*|*stripe*|*--project-name=*|*secrets/firebase-keys*|*personal-keys.env*) : ;;
    *codex-work*|*api.openai.com*|*generativelanguage.googleapis.com*) : ;;
    *"${project:-firebase}"*) : ;;
    *) [ $more = 1 ] || exit 0 ;;
  esac
  shopt -u nocasematch
fi

ROOT="$(cd "${0%/*}/.." 2>/dev/null && pwd)"
JUDGE="$ROOT/bin/haiku_judge.py"

# mention_only <literal>: true when the shared Haiku step (bin/haiku_judge.py, kind resource-mention)
# reads the command as only MENTIONING the other boundary's literal (a grep pattern, a doc line, a
# commit message) rather than reading the file or passing the id to a CLI. Only the substring rules
# below call it; account, MCP-boundary, prod-write and model-API rules are facts and never ask. No
# verdict (timeout, error, CLAUDE_HAIKU_JUDGE=off) returns false, so the deny stands: fail CLOSED.
mention_only() {
  [ -f "$JUDGE" ] || return 1
  "$PY" -c 'import json,sys; print(json.dumps({"command": sys.argv[1][:2000], "literal": sys.argv[2]}))' "$cmd" "$1" \
    | "$PY" "$JUDGE" ask resource-mention >/dev/null 2>&1
}

# --- identity overlay: the work/personal values this guard compares against ---
WORK_EMAIL=""; WORK_LOGINS=""; PERSONAL_EMAIL=""; WORK_PROJECTS_RE=""; PERSONAL_PROJECT=""
if [ -f "$ID_FILE" ] && command -v jq >/dev/null 2>&1; then
  # One jq start for all five; each falls back alone, so one odd field never empties the others.
  # Each is one line: a line break inside a value would hand every later one the wrong text and let a crossing pass.
  # Work logins come last: workEmail plus the optional workClaudeLogins list, one per line.
  # Project ids form a regex alternation, longest first so a prefix can't shadow a longer id.
  {
    IFS= read -r WORK_EMAIL; IFS= read -r PERSONAL_EMAIL; IFS= read -r WORK_PROJECTS_RE; IFS= read -r PERSONAL_PROJECT
    WORK_LOGINS="$(cat)"
  } < <(jq -r 'def line: gsub("\n"; "");
      (try (.workEmail // "" | tostring | line) catch ""), (try (.personalEmail // "" | tostring | line) catch ""),
      (try ((.workCloudProjects // []) | sort_by(-length) | join("|") | line) catch ""), (try (.personalCloudProject // "" | tostring | line) catch ""),
      (try (([.workEmail // empty] + (.workClaudeLogins // [])) | map(select(length > 0)) | unique | .[]) catch empty)' "$ID_FILE" 2>/dev/null)
fi

# The project whose profile decides the rules. bin/boundaries.py resolves it (git origin, then path).
dir="${CLAUDE_PROJECT_DIR:-$PWD}"
BOUNDARIES_PY="$ROOT/bin/boundaries.py"
# profile_class: work|personal for this repo. No answer (unreadable overlay, two profiles matching one repo,
# a failed lookup) is personal, the same default a missing workOrgMatch or origin always gave.
profile_class() {
  AGENT_IDENTITY_FILE="$ID_FILE" "$PY" "$BOUNDARIES_PY" which --cwd "$dir" 2>/dev/null | cut -f3
}

deny() {
  "$PY" -c 'import sys,json
print(json.dumps({"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":sys.argv[1]}}))' "$1"
  exit 0
}

# is_cmd <program>: true only when <program> is INVOKED (command position) in $cmd —
# at the start, after a shell separator (; & | (), or after leading VAR=val assignments.
# This deliberately does NOT match the program name appearing inside a quoted argument
# (e.g. codex exec "...firebase..." or git commit -m "fix firebase") so prose never trips
# a CLI-account check. Command-position wrappers (exec, command, nohup, time, env, sudo) are
# transparent, so `cd x && exec stripe listen` is still an invocation of stripe.
# Case-sensitive: real CLI names are lowercase.
is_cmd() {
  case "$cmd" in *"$1"*) ;; *) return 1 ;; esac  # a name that is nowhere in the text is not run: no grep for it
  printf '%s' "$cmd" | grep -qE "(^|[;&|(]|&&|\|\|)[[:space:]]*(((exec|command|nohup|time|env|sudo)[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]*[[:space:]]+)*)*$1([[:space:]]|$)"
}

# A shell, a loop or a runner can start stripe where is_cmd doesn't look: "bash -c '…'", "timeout 5 …", "… | sh". This prints one line
# for each call, with only the words that name its account, and "live write" for each that changes something in the live account, read
# with the guards' one shell reader (secret-echo-guard.py). What it can't read adds nothing, so the rules still stand on the text as
# typed. A call from inside a file or a program stays unseen.
stripe_calls() {
  local code
  IFS= read -rd '' code <<'PY'
import importlib.util, os, re, sys
spec = importlib.util.spec_from_file_location("reader", sys.argv[1])
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)
# What starts another command: its short options that take a word, and how many words of its own come first.
RUNS = {"sudo": ("ughpCTrtU", 0), "env": ("uCP", 0), "xargs": ("IJLnPsEdaRS", 0), "timeout": ("ks", 1), "gtimeout": ("ks", 1),
        "nice": ("n", 0), "stdbuf": ("ioe", 0), "time": ("fo", 0), "exec": ("a", 0), "caffeinate": ("tw", 0), "taskpolicy": ("cdglt", 0),
        "watch": ("n", 0), "parallel": ("jNn", 0), "flock": ("wE", 1), "setsid": ("", 0), "ionice": ("cn", 0), "su": ("", 0),
        "npx": ("p", 0), "bunx": ("p", 0), "function": ("", 1), "trap": ("", 0), "ssh": ("bcDEeFIiJLlmOopQRSWw", 1)}
VERBS = {"npm": ("exec", "x"), "pnpm": ("exec", "dlx"), "yarn": ("exec", "dlx"), "bun": ("x",), "hc": ("exec", "run")}
LONG = {"--user", "--group", "--unset", "--chdir", "--signal", "--kill-after", "--adjustment", "--max-args", "--max-procs", "--package",
        "--name", "--cwd", "--on", "--label", "--parent", "--timeout", "--env"}
OURS = {"local-capacity.py", "native-slot.sh", "connector_registry.py"}  # `<one of them> run … -- <command>`
KEY = "STRIPE_API_KEY="
TOOL = re.compile(r"(?:@stripe/cli|(?:.*/)?stripe)(?:@[\w.-]+)?")
ACCOUNT = re.compile(r"--project-name=|--help|(--)?version|-h")
# The words that only read. Of the 931 API commands in the tool's own list (github.com/stripe/stripe-cli, pkg/cmd/resources, 1.41.2 and
# the newest of 31 Dec 2026) each that sends a GET holds one of these after its first word, and of the others only `invoices
# create_preview`, which creates nothing. A word nobody knows counts as a write. ITSELF is about the tool, not the account
# (docs.stripe.com/cli).
READS = re.compile(r"(?:list|retrieve|get)(?:_\w+)?|(?:create_)?preview|preview_lines|search|find|me|pdf|persons|capabilities|(?:balance|source)_transactions")
ITSELF = {"get", "listen", "logs", "login", "logout", "open", "config", "status", "version", "whoami", "switch", "help", "completion", "samples",
          "serve", "resources", "feedback", "community", "docs", "upgrade", "daemon", "plugin", "overview", "agent", "reauth", "sandbox", "sandboxes"}
ALONE = {"--live", "--dry-run", "--confirm", "-c", "--show-headers", "-s", "--dark-style", "--help", "-h", "--version", "--yes", "-y", "--json"}
LIVE = re.compile(r"(?<![a-z])(?:live|prod|production)(?![a-z])", re.I)  # in the name of a key or a profile
HEREDOC = re.compile(r"^([^\n]*(?<!<)<<(?!<)-?[ \t]*(['\"]?)(\w+)\2[^\n]*)\n(.*?)^[ \t]*\3[ \t]*$", re.S | re.M)


def live_write(args, piped, key):
    """Whether this call changes something in the live account. KEY is the one it gets from its surroundings, "" for none."""
    said, own, live, rest = [], set(), any(re.fullmatch(r"--live(?:=(?:1|t|true))?", a, re.I) for a in args), list(args)
    while rest:
        name, given, value = rest.pop(0).partition("=")
        if not name.startswith("-"):
            said.append(name)
            continue
        own.add(name if value.lower() != "false" else "")
        if not given and name not in ALONE and rest:
            value = rest.pop(0)
        live = live or name in ("--api-key", "--project-name", "-p") and bool(LIVE.search(value))
    if own & {"--help", "-h", "--dry-run"} or not said or said[0] in ITSELF:
        return False
    if said[0] == "pay":  # sends money from the account that is logged in, and has no test switch
        return True
    return (live or bool(LIVE.search(key))) and (piped or len(said) > 1) and not any(READS.fullmatch(w) for w in said[1:])


def started(words):
    """(what runs in the end, whether its arguments come from a pipe, the key it gets, whether a route of ours gives it):
    `sudo -u me timeout 10s X a` runs `X a`."""
    piped, key, route = False, "", False
    while words:
        base, rest = os.path.basename(words[0]), words[1:]
        dash = words.index("--") if "--" in words else 0
        if P.ASSIGN_RE.match(words[0]):
            key = words[0] if words[0].startswith(KEY) else key
            words = rest
            continue
        ours = {os.path.basename(w) for w in words[:dash]} & OURS if "run" in words[:dash] else ()
        if ours:
            if "connector_registry.py" in ours:  # `run <provider> <route> --`: each of them is a real account, but one for tests
                key, route = "test" if re.search("test|sandbox", " ".join(words[:dash])) else "live", True
            words = words[dash + 1:]
            continue
        if rest and rest[0] in VERBS.get(base, ()):
            rest = rest[1:]
        elif base not in RUNS and base not in P.WRAPPERS or base == "command" and rest[:1] in (["-v"], ["-V"]):
            break
        letters, own = RUNS.get(base, ("", 0))
        takes = re.compile(rf"-[A-Za-z0-9]*[{letters or '-'}]")
        for step in range(own + 1):
            rest = rest[1:] if step else rest
            while rest and rest[0].startswith("-"):
                rest = rest[2 if rest[0] in LONG or rest[0] != "--" and takes.fullmatch(rest[0]) else 1:]
        piped = piped or base in ("xargs", "parallel")
        # A runner that got its command as one text gives it to a shell, and ssh does so with all its words.
        words = ["sh", "-c", " ".join(rest)] if rest and (base == "ssh" or re.search(r"\s", rest[0])) else rest
    return words, piped, key, route


def commands(cmd):
    words = cmd.texts()
    if words and os.path.basename(words[0]) == "find":
        return [words[i + 1:] for i, w in enumerate(words) if w in ("-exec", "-execdir", "-ok", "-okdir")]
    return [words]


def reads_stdin(words):
    return bool(words) and os.path.basename(words[0]) in P.SHELLS and (
        "-s" in words or all(w.startswith("-") or w == "/dev/stdin" for w in words[1:]))


def calls(text, key="", depth=0):
    """(its arguments, whether more come from a pipe, its key, whether a route of ours gives that) of each call in TEXT."""
    if depth > 5 or "stripe" not in text:
        return
    for doc in HEREDOC.finditer(text):
        if any(reads_stdin(started(words)[0]) for cmd in P.parse(doc[1]) for words in commands(cmd)):
            yield from calls(doc[4], key, depth + 1)
    todo = [P.parse(text)]
    while todo:
        said = ""  # what the steps before it in a pipe print
        for cmd in todo.pop():
            todo += cmd.substs
            inside = " ".join(w for sub in cmd.substs for c in sub for w in c.texts())  # `KEY=$(grep LIVE .env)`: the reader cuts it out
            whole = cmd.texts()
            if whole[:1] == ["export"] or all(P.ASSIGN_RE.match(w) for w in whole):
                key = next((f"{w} {inside}" for w in whole if w.startswith(KEY)), key)
            for words in commands(cmd):
                words, piped, own, route = started(words)
                own = f"{own} {inside}" if own.startswith(KEY) else own or key
                if not words:
                    continue
                if TOOL.fullmatch(words[0]) and (piped or words[1:]):  # alone it only prints its help, or is a `case` pattern
                    yield [a.replace(P.DYN, f" {inside} ") for a in words[1:]], piped, own, route
                body = P.shell_body(words)
                if body is None and reads_stdin(words):
                    body = "\n".join([said, *(target for _, op, target in cmd.redirs if op == "<<<")])
                if body:
                    yield from calls(body, own, depth + 1)
                if os.path.basename(words[0]) in ("echo", "printf"):
                    said = re.sub(r"%[a-z]", " ", " ".join(w for w in words[1:] if not w.startswith("-"))).replace("\\n", "\n")
            said = said if cmd.op in ("|", "|&") else ""


for args, piped, key, route in calls(sys.stdin.read()):
    if not route:
        print("stripe", *(re.sub(r"[\s;&|()#\"']", "_", a) for a in args if ACCOUNT.match(a)))
    if live_write(args, piped, key):
        print("live write")
PY
  printf '%s' "$cmd" | "$PY" -c "$code" "$ROOT/hooks/secret-echo-guard.py" 2>/dev/null
}
runs_stripe() { cmd="$pay" is_cmd stripe; }  # typed at the start of a step, or started from inside one

# --- connector registry: data-driven work/personal boundary + read-only/gated lookups ---
# One loader (bin/connector_registry.py) reads both registry roots named in the identity overlay
# (connectorRoots), so the guard has no parser of its own and no blind spot for a shared route.
# It runs only when a rule below needs it (an MCP tool, a bare stripe), never on every Bash call.
REGISTRY="$ROOT/bin/connector_registry.py"
FACTS=""; FACTS_FOR=""
guard_facts() { # $1=server -> JSON {boundaries, readOnly, gated} for this repo (cached per call)
  [ "$FACTS_FOR" = "$1" ] && { printf '%s' "$FACTS"; return 0; }
  FACTS_FOR="$1"
  FACTS="$(AGENT_IDENTITY_FILE="$ID_FILE" "$PY" "$REGISTRY" guard-facts "$1" --cwd "$dir" 2>/dev/null || true)"
  printf '%s' "$FACTS"
}
# A connector NAME can appear under more than one boundary (e.g. `firebase` is work for one project AND
# personal for another), so boundary isolation uses the SET of boundaries the name appears under across
# BOTH roots: deny only if that set is non-empty and does NOT include the current repo's boundary.
connector_boundaries() { # $1=server -> unique boundaries across the registry, one per line
  command -v jq >/dev/null 2>&1 || return 0
  guard_facts "$1" | jq -r '.boundaries[]?' 2>/dev/null
}
connector_field() { # $1=server $2=readOnly|gated, this repo's route first, else a same-boundary route
  command -v jq >/dev/null 2>&1 || return 0
  guard_facts "$1" | jq -r --arg k "$2" '.[$k] // empty' 2>/dev/null
}
connector_cli_profile() { # $1=CLI name -> the profile THIS project pins for it (empty if none declared)
  AGENT_IDENTITY_FILE="$ID_FILE" "$PY" "$REGISTRY" cli-profile "$1" --cwd "$dir" 2>/dev/null || true
}

# MCP servers that spend a model-API key. Each must be declared in EXACTLY ONE boundary in the
# registry. Undeclared, declared twice, no jq or an unreadable record all deny, because the
# generic isolation below only denies a server whose declared boundary differs from this repo's.
MODEL_KEY_SERVERS="pal"

# --- all other MCP tools: data-driven work/personal isolation + prod read-only/gated write-guard ---
case "$tool" in
  mcp__*)
    _rest="${tool#mcp__}"; _server="${_rest%%__*}"; _mtool="${_rest#*__}"
    _bs="$(connector_boundaries "$_server")"
    # This repo's boundary as the registry sees it: the profile's own root name, else work|personal.
    # Empty only when two profiles match the repo; then a declared server matches nothing and is denied.
    _cur="$(command -v jq >/dev/null 2>&1 && guard_facts "$_server" | jq -r '.session // empty' 2>/dev/null)"
    case " $MODEL_KEY_SERVERS " in
      *" $_server "*)
        [ "$(printf '%s\n' "$_bs" | sed '/^$/d' | wc -l | tr -d ' ')" = "1" ] || \
          deny "Blocked: MCP server '$_server' spends a model-API key and its boundary is not declared (or is declared twice). Declare ONE '$_server' route in one registry root (references/connectors-setup.md, Model-API keys). Undeclared means denied." ;;
    esac
    if [ -n "$_bs" ] && ! printf '%s\n' "$_bs" | grep -qxF "$_cur"; then
      deny "Blocked by work/personal and profile isolation: MCP server '$_server' is not a ${_cur:-<unresolved: two profiles match this repo>} connector (it belongs to: $(printf '%s' "$_bs" | tr '\n' ' ')). Work, personal and each profile's resources must not cross."
    fi
    case "$_mtool" in
      *delete*|*set_*|*_set|*update*|*create*|*write*|*remove*|*send*)
        if [ "$(connector_field "$_server" readOnly)" = "true" ]; then
          deny "PROD is READ-ONLY: '$_server' must not run a write tool ($_mtool). To write, tell the user UP FRONT: run '/sk:setup-connectors enable-prod-write', then confirm the exact change. No prod data changes until then."
        fi
        if [ "$(connector_field "$_server" gated)" = "true" ] && [ "${AGENT_PROD_WRITE_OK:-0}" != "1" ]; then
          deny "GATED write on '$_server' ($_mtool): needs the user's explicit per-write confirmation. Ask FIRST, name the exact change, proceed only on an explicit yes."
        fi
        ;;
    esac
    exit 0
    ;;
esac

# --- Bash tool: enforce isolation in BOTH directions ---
# Note: `git add` is intentionally NOT gated here — normal staging must always work. Secrets are kept
# out of repos by the design (files live in ~/.agents / ~/.config), the .gitignore layers (global
# `~/.gitignore_global` ignores `.env.op`, `*serviceAccountKey*.json`, `.firebase/` so `git add .` never
# stages them), and gitleaks/pre-commit content scanning — not by blocking git commands.
if [ "$tool" = "Bash" ]; then
  calls="" pay="$cmd" live=0
  case "$cmd" in *stripe*) calls="$(stripe_calls)"; pay="$cmd"$'\n\n'"$calls" ;; esac
  case $'\n'"$calls"$'\n' in *$'\n'"live write"$'\n'*) live=1 ;; esac

  # A command that ONLY drives git is exempt. The header contract above says git is allowed
  # everywhere and the guard's own contract entry says staging must always work, but the
  # NAME-based rules below matched anywhere in the command text, so a boundary name appearing
  # as a FILE PATH blocked reading the file (e.g. `git diff connectors/<other-boundary>.json`
  # denied the manifest that documents that boundary). A name in a path is a file being read,
  # not a resource being used — a name in a path is data, not a boundary crossing.
  # A compound that also invokes any other CLI is NOT pure git and falls through
  # to every rule below, so `git pull && firebase --project <other> deploy` is still denied.
  if is_cmd git && \
     ! { is_cmd firebase || is_cmd gcloud || is_cmd gsutil || is_cmd bq || is_cmd aws \
         || [ -n "$calls" ] || is_cmd stripe || is_cmd codex || is_cmd gh || is_cmd npx || is_cmd node \
         || is_cmd python3 || is_cmd curl || is_cmd wget || is_cmd op || is_cmd sh || is_cmd bash; }; then
    exit 0
  fi

  if is_cmd curl || is_cmd wget; then
    case "$cmd" in
      *api.openai.com*|*generativelanguage.googleapis.com*)
        deny "Blocked: shell calls to model APIs are denied in every repo. The only API route is the pal MCP, inside its declared boundary, with Simon's per-call yes (rules/spend-approval.md). Workers and reviews stay on the subscription." ;;
    esac
  fi
  if is_cmd codex; then
    case "$cmd" in
      *codex-work*) deny "Subscription-only Codex: the old API home is retired. Use ~/.agents/bin/codex-launch.py with the existing ChatGPT login." ;;
    esac
  fi

  # A cloud project another profile owns (its `cloudProjects` in the identity overlay), driven by firebase or
  # gcloud. Same match shape as the work-project rule below. No profiles, no list, no lookup (fail open); a repo
  # two profiles match lists every declared project (fail closed, like the MCP rule).
  if is_cmd firebase || is_cmd gcloud; then
    _foreign="$(AGENT_IDENTITY_FILE="$ID_FILE" "$PY" "$BOUNDARIES_PY" foreign-projects --cwd "$dir" 2>/dev/null || true)"
    while IFS=$'\t' read -r _fp _fprof; do
      [ -n "$_fp" ] || continue
      _fre="$(printf '%s' "$_fp" | sed 's/[][\.*^$+?(){}|/]/\\&/g')"
      if printf '%s' "$cmd" | grep -qiE "(project[[:space:]=]+|use[[:space:]]+)${_fre}([^[:alnum:]-]|$)"; then
        deny "Blocked by profile isolation: '$_fp' is a cloud project of the '$_fprof' profile, and this repo belongs to another profile. Use this profile's own project."
      fi
    done <<< "$_foreign"
  fi

  is_work=0
  [ "$(profile_class)" = "work" ] && is_work=1
  if [ "$is_work" -eq 1 ]; then
    # WORK repo: block PERSONAL resources.
    # Personal cloud project id (from the overlay) used anywhere in the command.
    if [ -n "$PERSONAL_PROJECT" ]; then
      case "$cmd" in
        *"$PERSONAL_PROJECT"*) mention_only "$PERSONAL_PROJECT" || deny "Blocked by work-resource policy: '$PERSONAL_PROJECT' is your PERSONAL Firebase/GCP project. Work uses your work cloud projects only." ;;
      esac
    fi
    case "$cmd" in
      *secrets/firebase-keys*) mention_only "secrets/firebase-keys" || deny "Blocked by work-resource policy: personal service-account key path. Work must use work credentials." ;;
      *personal-keys.env*)     mention_only "personal-keys.env" || deny "Blocked by work-resource policy: '~/.config/personal-keys.env' holds your PERSONAL API keys. Work must not read personal keys." ;;
      *--project-name=personal*) deny "Blocked by work-resource policy: a Stripe PERSONAL profile (--project-name=personal) in a work repo. Use your work Stripe profile." ;;
    esac

    # Stripe LIVE (production) writes are gated; live reads are fine. What a call does decides (live_write), and three words in the text.
    if is_cmd stripe && printf '%s' "$cmd" | grep -qE -- '(--live|--project-name=work-prod)'; then
      case "$cmd" in
        *" post "*|*" delete "*|*" post"|*" delete"|*" trigger "*) live=1 ;;
      esac
    fi
    [ $live = 0 ] || [ "${AGENT_PROD_WRITE_OK:-0}" = "1" ] || deny "Blocked: Stripe LIVE/production write. Ask the user FIRST and get explicit confirmation for this exact change; live reads are fine, live writes are gated."

    # Firebase CLI has a single GLOBAL active account; in a work repo it must be the work one.
    if is_cmd firebase; then
      case "$cmd" in
        *login:use*|*login:list*|*login:add*|*logout*|*--account*|*--help*|*" help"*) : ;;
        *)
          fb_active="$(firebase login:list 2>/dev/null | grep -iE 'logged in as' | head -1)"
          # Empty WORK_EMAIL, or an unreadable active account, fails open (the "" arm + a
          # match-everything glob when WORK_EMAIL is empty both land on the allow branch).
          case "$fb_active" in
            ""|*"$WORK_EMAIL"*) : ;;  # work account active, or can't determine (fail open)
            *) deny "Blocked by work-resource policy: the Firebase CLI active account is not your WORK account (${WORK_EMAIL:-your work email}), but this is a work repo. Switch first: firebase login:use ${WORK_EMAIL:-<your-work-email>}  (or pass --account ${WORK_EMAIL:-<your-work-email>})." ;;
          esac
          ;;
      esac
    fi
  else
    # PERSONAL / other repo: block WORK resources (mirror image of the above).
    # The work account as an ARGUMENT to a CLI that actually switches accounts. Gated on the CLI
    # being invoked, so the address merely appearing in prose — a commit message, a quoted argument,
    # a doc being echoed — is not a block. That is the false-positive class that retired the old
    # text-matching security guard, and hooks/work-resource-guard.test.py pins it.
    # Every listed work account counts (workEmail + workClaudeLogins), so a second work login is
    # blocked here exactly like the first.
    if [ -n "$WORK_LOGINS" ] && { is_cmd firebase || is_cmd gcloud || is_cmd aws || is_cmd gh || is_cmd npx; }; then
      while IFS= read -r work_login; do
        [ -n "$work_login" ] || continue
        if printf '%s' "$cmd" | grep -qF "$work_login" && ! mention_only "$work_login"; then
          deny "Blocked by personal-resource policy: '$work_login' is your WORK account. Personal repos must use ${PERSONAL_EMAIL:-your personal account}."
        fi
      done <<< "$WORK_LOGINS"
    fi

    # Stripe profile rules. Both are gated on is_cmd so the flag merely APPEARING in a commit message,
    # a test script or a quoted argument never trips them — the same false-positive class that retired
    # the old text-matching security guard.
    if runs_stripe; then
      case "$cmd" in
        *--project-name=work*) deny "Blocked by personal-resource policy: a Stripe WORK profile (--project-name=work*) in a personal repo. Use your personal Stripe profile." ;;
      esac
    fi

    # A BARE `stripe` command is the hole the rule above cannot see: with no --project-name it falls
    # through to the CLI's [default] profile, which on your machine may be the WORK account holding a
    # LIVE key. So require a profile to be pinned; the work variants are already denied just above.
    # The expected name comes from this project's manifest, so the guard stays data-driven.
    if runs_stripe; then
      # Each call says it for itself: a pin, "-h" or "version" in a step beside it vouches for nothing.
      own="stripe([[:space:]]([^;&|()#\"']|\"[^\"]*\"|'[^']*'|\\$\\([^()]*\\))*)?([[:space:]](--project-name=|--help|(--)?version)| -h)"
      bare="$(printf '%s' "$pay" | sed -E -e ':a' -e '/\\$/{' -e '$!{' -e 'N' -e 'ba' -e '}' -e '}' -e "s/$own/shown /g")" || bare="$pay"
      if cmd="$bare" is_cmd stripe; then
        # An explicit key is not a fall-through to [default]: it names the account directly. Allow
        # --api-key / STRIPE_API_KEY= unless the value is a literal live-mode key, which has no
        # business in a command line (read it from the app's env file instead).
        if printf '%s' "$cmd" | grep -qE -- '(--api-key[ =]|STRIPE_API_KEY=)' \
           && ! printf '%s' "$cmd" | grep -qE -- '[rs]k_live_'; then
          exit 0
        fi
        _sp="$(connector_cli_profile stripe)"
        deny "Blocked by personal-resource policy: a bare 'stripe' command in a personal repo uses the CLI's [default] profile, which on your machine may be your WORK account (live key). Pin the personal profile explicitly: stripe --project-name=${_sp:-<your-personal-profile>} ...${_sp:+  (create it once with: stripe login --project-name=$_sp)}"
      fi
    fi

    # Work Firebase/GCP project ids used with firebase/gcloud.
    if [ -n "$WORK_PROJECTS_RE" ] \
       && printf '%s' "$cmd" | grep -qiE '(firebase|gcloud)' \
       && printf '%s' "$cmd" | grep -qiE "(project[[:space:]=]+|use[[:space:]]+)($WORK_PROJECTS_RE)([^[:alnum:]-]|$)"; then
      deny "Blocked by personal-resource policy: your work cloud projects are for work repos only. Personal repos use '${PERSONAL_PROJECT:-your personal project}'."
    fi

    # Firebase CLI has a single GLOBAL active account; in a personal repo it must be personal.
    # (Skip account-management/help subcommands so the fix itself isn't blocked. If the command
    #  pins --account explicitly, trust that; an --account <work-email> is already caught above.)
    if [ -n "$WORK_EMAIL" ] && is_cmd firebase; then
      case "$cmd" in
        *login:use*|*login:list*|*login:add*|*logout*|*--account*|*--help*|*" help"*) : ;;
        *)
          fb_active="$(firebase login:list 2>/dev/null | grep -iE 'logged in as' | head -1)"
          case "$fb_active" in
            *"$WORK_EMAIL"*) deny "Blocked by personal-resource policy: the Firebase CLI active account is $WORK_EMAIL (WORK), but this is a personal repo. Switch first: firebase login:use ${PERSONAL_EMAIL:-<your-personal-email>}  (or pass --account ${PERSONAL_EMAIL:-<your-personal-email>})." ;;
          esac
          ;;
      esac
    fi
  fi
  exit 0
fi

exit 0
