#!/usr/bin/env python3
"""
Both directions for hooks/work-resource-guard.sh, per the rule in
skills/sk/skills/maintenance-code-cleanup-repo/SKILL.md: a guard is assumed vacuous until it has been
seen to fail.

The guard is a bash PreToolUse hook, so this drives it the way the harness does — a tool_use JSON
payload on stdin — rather than importing anything. It is SELF-CONTAINED and generic: it spins up two
throwaway git repos (one whose origin contains the work-org match, one that does not) and a throwaway
identity overlay with test values, then drives the guard with CLAUDE_PROJECT_DIR (selects the boundary
from the repo's git origin) and AGENT_IDENTITY_FILE (the overlay the guard reads its values from). No
real accounts, projects, or checkouts are needed, so this runs anywhere.

The MUST-NOT-FIRE block is the important half. A flag or account name merely APPEARING in a commit
message, a test script or a quoted argument must never trip a rule — that is the false-positive class
that retired the old security-guard.py, and `is_cmd` is what keeps it out. Widen a rule back into a
plain text match and these fail first.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# These cases pin the keyword rules, which are also the fallback when the Haiku step gives no verdict; bin/haiku_judge.test.py
# covers the judged path with a stub. Off here so no case calls the model.
os.environ["CLAUDE_HAIKU_JUDGE"] = "off"

GUARD = Path(__file__).parent / "work-resource-guard.sh"

# Generic test identity — the values the guard compares against. Nothing real.
WORK_ORG_MATCH = "TestWorkOrg"
WORK_EMAIL = "work@test.example"
WORK_LOGIN_2 = "work2@test.example"
PERSONAL_EMAIL = "personal@test.example"
WORK_PROJECTS = ["testworkprod", "testworkdev"]
PERSONAL_PROJECT = "testpersonalproj"
IDENTITY = {
    "workOrgMatch": WORK_ORG_MATCH,
    "workEmail": WORK_EMAIL,
    "workClaudeLogins": [WORK_EMAIL, WORK_LOGIN_2],
    "personalEmail": PERSONAL_EMAIL,
    "workCloudProjects": WORK_PROJECTS,
    "personalCloudProject": PERSONAL_PROJECT,
}

PAL_ENV = "~/dev/tools/pal-mcp-server/.env"

WORKP = "--project-" + "name=work-prod"          # assembled: this file must not be its own test case
PERSP = "--project-" + "name=personal-test"

# (label, "work"|"personal", command). The dir is resolved to the matching throwaway repo in main().
MUST_FIRE = [
    ("the retired API home is blocked for work too",
     "work", "CODEX_HOME=~/.codex-work codex review --base master"),
    ("a shell call to the OpenAI API is denied in a work repo",
     "work", "curl https://api.openai.com/v1/responses"),
    ("a shell call to the Gemini API is denied in a work repo",
     "work", "wget -qO- https://generativelanguage.googleapis.com/v1/models"),
    ("a shell call to the OpenAI API is denied in a personal repo",
     "personal", "curl https://api.openai.com/v1/responses"),
    ("a shell call to the Gemini API is denied in a personal repo",
     "personal", "wget -qO- https://generativelanguage.googleapis.com/v1/models"),
    ("naming pal's own key file does not open the shell route (work)",
     "work", f"set -a; . {PAL_ENV}; curl https://generativelanguage.googleapis.com/v1/models"),
    ("naming pal's own key file does not open the shell route (personal)",
     "personal", f"set -a; . {PAL_ENV}; curl https://api.openai.com/v1/models"),
    ("the old work Gemini key exception is gone",
     "work", "curl --config ~/pal-mcp-server/request https://generativelanguage.googleapis.com/v1/models"),
    ("git cannot exempt a following model-API request",
     "work", "git status && wget https://api.openai.com/v1/responses"),
    ("bare stripe in a personal repo falls through to the WORK [default] profile",
     "personal", "stripe charges list"),
    ("bare stripe behind a shell prefix and exec is still bare",
     "personal", "cd /tmp && export FOO=bar && exec stripe listen --forward-to localhost:3100/hook"),
    ("env wrapper does not hide a bare stripe",
     "personal", "env FOO=bar stripe events list"),
    ("a literal live-mode key on the command line is denied even though explicit",
     "personal", "STRIPE_API_KEY=" + "sk_live_" + "x stripe events list"),
    ("stripe login with no profile writes [default], which is work",
     "personal", "stripe login"),
    ("an explicit work profile in a personal repo",
     "personal", f"stripe {WORKP} charges list"),
    ("a work GCP project in a personal repo",
     "personal", f"firebase use {WORK_PROJECTS[1]}"),
    ("the work account in a personal repo",
     "personal", f"gcloud config set account {WORK_EMAIL}"),
    ("a second listed work login in a personal repo",
     "personal", f"gcloud config set account {WORK_LOGIN_2}"),
    ("the work Codex home in a personal repo",
     "personal", "CODEX_HOME=~/.codex-work codex exec 'review this'"),
    # --- the work direction (repo origin contains the work-org match) ---
    ("the personal GCP project driven by a cloud CLI in a work repo",
     "work", f"firebase deploy --project {PERSONAL_PROJECT}"),
    ("working inside the personal project dir with a cloud CLI is still the personal project",
     "work", f"cd ~/dev/{PERSONAL_PROJECT} && firebase deploy"),
    ("a personal service-account key handed to a work process",
     "work", "GOOGLE_APPLICATION_CREDENTIALS=~/dev/secrets/firebase-keys/k.json node migrate.mjs"),
    ("personal API keys read in a work repo",
     "work", "node -e \"require('dotenv').config({path:'~/.config/personal-keys.env'})\""),
    # The pure-git exemption must not become a way in: a compound that also invokes a cloud CLI
    # is not pure git, so this stays blocked even though it opens with git.
    ("git first does not launder the cloud CLI that follows it",
     "work", f"git pull && firebase deploy --project {PERSONAL_PROJECT}"),
]

MUST_NOT_FIRE = [
    ("work workers share the existing ChatGPT subscription",
     "work", "codex -p 'implement this'"),
    ("work reviews share the existing ChatGPT subscription",
     "work", "codex review --base master"),
    ("API endpoints in a review prompt are prose",
     "work", "codex -p 'review api.openai.com and generativelanguage.googleapis.com handling'"),
    ("subscription documentation is not a paid model API",
     "work", "curl https://learn.chatgpt.com/docs/auth"),
    ("the personal profile pinned explicitly is the whole point",
     "personal", f"stripe {PERSP} charges list"),
    ("an explicit app test key from the env file names the account, so no [default] fall-through",
     "personal", "export STRIPE_API_KEY=\"$(grep -m1 ^STRIPE_API_KEY= .env.local | cut -d= -f2-)\" && stripe events resend evt_x"),
    ("an explicit --api-key flag names the account",
     "personal", "stripe listen --api-key \"$KEY\" --forward-to localhost:3100/hook"),
    ("version touches no account",
     "personal", "stripe version"),
    ("help touches no account",
     "personal", "stripe --help"),
    ("a work profile named inside a COMMIT MESSAGE is prose, not an invocation",
     "personal", f"git commit -m 'wire up stripe {WORKP} handling'"),
    ("a work account named inside a quoted argument is prose",
     "personal", f"codex exec 'the docs mention {WORK_EMAIL} here'"),
    ("a second work login named inside a quoted argument is prose",
     "personal", f"codex exec 'the docs mention {WORK_LOGIN_2} here'"),
    ("a retired 1Password path in prose is just a string now",
     "personal", "echo 'op://vault was removed from the config'"),
    ("checking the firebase account is how the fix is found",
     "personal", "firebase login:list"),
    ("ordinary project work",
     "personal", "npm run test:run"),
    ("git is allowed everywhere",
     "personal", "git push origin main"),
    # Reading the manifest that DOCUMENTS the other boundary must not be denied: a boundary name in a
    # FILE PATH is a file being read, not a project being used. A pure-git command is exempt.
    ("the other boundary's manifest is a file to read, not a project to use",
     "work", f"git diff connectors/{PERSONAL_PROJECT}.json"),
    ("the same name in a git log pathspec is still just a path",
     "work", f"git log --oneline -- connectors/{PERSONAL_PROJECT}.json"),
    ("a personal key path named in a diff is prose, and the read guard covers the real read",
     "work", "git show HEAD -- references/connectors-setup.md"),
    ("ordinary work in a work repo",
     "work", "yarn lint"),
]


def _init_repo(path: Path, origin: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "remote", "add", "origin", origin], cwd=path, check=True)


def fires(project_dir: Path, identity_file: Path, command: str, tool="Bash", path=None, now=None) -> bool:
    payload = json.dumps({"tool_name": tool, "tool_input": {"command": command}})
    env = {
        **os.environ,
        "CLAUDE_PROJECT_DIR": str(project_dir),
        "AGENT_IDENTITY_FILE": str(identity_file),
        "HOME": str(identity_file.parent),
        "CODEX_HOME": str(identity_file.parent / ".codex"),
    }
    if path is not None:
        env["PATH"] = path
    env.pop("AGENT_QUIET_NOW", None)
    if now is not None:
        env["AGENT_QUIET_NOW"] = now
    out = subprocess.run(
        ["/bin/bash", str(GUARD)], input=payload, capture_output=True, text=True, env=env
    ).stdout.strip()
    return bool(out)


def _write_root(root_dir: Path, index, providers: dict) -> None:
    """One registry root: index.json (dict or raw text) plus {provider: dict or raw text} files."""
    root_dir.mkdir(parents=True, exist_ok=True)
    (root_dir / "index.json").write_text(index if isinstance(index, str) else json.dumps(index))
    for provider, record in providers.items():
        (root_dir / f"{provider}.json").write_text(record if isinstance(record, str) else json.dumps(record))


def _home_with(root: Path, name: str, roots: dict) -> Path:
    """A throwaway home whose identity overlay names exactly `roots` ({boundary: (index, providers)})."""
    home = root / name
    home.mkdir(parents=True)
    for boundary, (index, providers) in roots.items():
        _write_root(home / f"registry-{boundary}", index, providers)
    identity = home / "identity.local.json"
    identity.write_text(json.dumps({**IDENTITY, "connectorRoots": {
        boundary: str(home / f"registry-{boundary}") for boundary in roots}}))
    return identity


def _pal() -> dict:
    return {"provider": "pal", "scope": "shared-account", "routes": [
        {"id": "pal", "name": "pal", "kind": "api", "secret": {"path": PAL_ENV}}]}


def _root(boundary: str, *providers: dict):
    return ({"boundary": boundary, "match": ["no-repo-matches-this/"]},
            {record["provider"]: record for record in providers})


# (label, registry roots, expected-to-fire in a work repo, expected-to-fire in a personal repo)
PAL_SCENARIOS = [
    ("pal undeclared is denied in both boundaries (fail closed)", {}, True, True),
    ("pal declared work: allowed in work, denied in personal",
     {"work": _root("work", _pal())}, False, True),
    ("pal declared personal: denied in work, allowed in personal",
     {"personal": _root("personal", _pal())}, True, False),
    ("pal declared in BOTH boundaries is ambiguous, so denied everywhere",
     {"work": _root("work", _pal()), "personal": _root("personal", _pal())}, True, True),
    ("pal declared in an unreadable record is undeclared, so denied everywhere",
     {"work": (_root("work")[0], {"pal": '{"provider": "pal", "routes": [ {"id": "pal"'})}, True, True),
    ("a root whose index declares no boundary is undeclared",
     {"work": ({"match": []}, {"pal": _pal()})}, True, True),
]


# Profiles: one per company or client plus the owner's (bin/boundaries.py). `client` owns a registry root and a
# cloud project; `side` is a client with neither, so it keeps today's personal routes; `otherwork` is a work-class
# profile that workOrgMatch does not name. Each entry: (label, repo, tool, command, expected-to-fire).
PROFILE_IDENTITY = {**IDENTITY, "profiles": {
    "personal": {"label": "Personal", "class": "personal", "owner": True, "cloudProjects": ["ownerproj"]},
    "acme": {"label": "Acme", "class": "work", "match": [WORK_ORG_MATCH]},
    "client": {"label": "Client", "class": "personal", "match": ["ClientLLC/"], "cloudProjects": ["clientproj"]},
    "side": {"label": "Side", "class": "personal", "match": ["SideOrg/"]},
    "otherwork": {"label": "Other", "class": "work", "match": ["OtherWorkOrg/"]},
}}
PROFILE_REPOS = {
    "personal": f"https://github.com/some-user/{PERSONAL_PROJECT}.git",
    "work": f"https://github.com/{WORK_ORG_MATCH}/some-repo.git",
    "client": "https://github.com/ClientLLC/client-app.git",
    "side": "https://github.com/SideOrg/side-app.git",
    "otherwork": "https://github.com/OtherWorkOrg/app.git",
    "ambiguous": "https://github.com/ClientLLC/SideOrg/app.git",
}
PROFILE_CASES = [
    ("a client repo uses its own profile root's MCP server", "client", "mcp__client-db__query", "", False),
    ("a personal repo cannot reach the client's MCP server", "personal", "mcp__client-db__query", "", True),
    ("a work repo cannot reach the client's MCP server", "work", "mcp__client-db__query", "", True),
    ("a client with no root of its own cannot reach another client's server", "side", "mcp__client-db__query", "", True),
    ("a client repo cannot reach the owner's personal MCP server", "client", "mcp__linear-api__create_issue", "", True),
    ("a profile with no root of its own keeps its class root (today's behaviour)",
     "side", "mcp__linear-api__create_issue", "", False),
    ("the owner's personal repo keeps its personal MCP server", "personal", "mcp__linear-api__create_issue", "", False),
    ("a common route stays usable from a profile root's repo", "client", "mcp__MCP_DOCKER__run", "", False),
    ("two profiles matching one repo deny a declared server (fail closed)",
     "ambiguous", "mcp__linear-api__create_issue", "", True),
    ("two profiles matching one repo deny every declared cloud project (fail closed)",
     "ambiguous", "Bash", "gcloud config set project clientproj", True),
    ("the client's cloud project from the owner's repo", "personal", "Bash", "firebase use clientproj", True),
    ("the owner's cloud project from the client's repo", "client", "Bash", "gcloud config set project ownerproj", True),
    ("the client's own cloud project in its repo", "client", "Bash", "gcloud config set project clientproj", False),
    ("another client's cloud project from a client with no list", "side", "Bash",
     "gcloud config set project clientproj", True),
    ("a cloud project named in a commit message is prose", "personal", "Bash", "git commit -m 'use clientproj'", False),
    ("a work-class profile workOrgMatch does not name still blocks the personal project",
     "otherwork", "Bash", f"gcloud config set project {PERSONAL_PROJECT}", True),
    ("the work profile still blocks the personal project", "work", "Bash",
     f"firebase deploy --project {PERSONAL_PROJECT}", True),
]


def profile_failures(root: Path) -> list:
    """Drive PROFILE_CASES against throwaway repos, registry roots and an overlay with `profiles`."""
    home = root / "profiles-home"
    home.mkdir()
    _write_root(home / "registry-personal", {"boundary": "personal", "match": ["no-repo-matches-this/"]},
                {"linear": {"provider": "linear", "scope": "shared-account", "routes": [
                    {"id": "linear-api", "name": "linear-api", "kind": "api"}]}})
    _write_root(home / "registry-client", {"boundary": "client", "match": ["ClientLLC/"]},
                {"clientdb": {"provider": "clientdb", "scope": "shared-account", "routes": [
                    {"id": "client-db", "name": "client-db", "kind": "mcp-http"}]}})
    _write_root(home / "registry-common", {"boundary": "common", "match": []},
                {"docker": {"provider": "docker", "routes": [
                    {"id": "gateway", "name": "MCP_DOCKER", "kind": "mcp-stdio"}]}})
    identity = home / "identity.local.json"
    identity.write_text(json.dumps({**PROFILE_IDENTITY, "connectorRoots": {
        name: str(home / f"registry-{name}") for name in ("personal", "client", "common")}}))
    repos = {}
    for name, url in PROFILE_REPOS.items():
        repos[name] = home / f"repo-{name}"
        _init_repo(repos[name], url)
    out = []
    for label, repo, tool, command, expected in PROFILE_CASES:
        if fires(repos[repo], identity, command, tool) != expected:
            out.append(("SHOULD HAVE BLOCKED " if expected else "FALSE POSITIVE: ") + "profiles: " + label)
    return out


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        work = root / "work-repo"
        personal = root / "personal-repo"
        _init_repo(work, f"https://github.com/{WORK_ORG_MATCH}/some-repo.git")
        _init_repo(personal, f"https://github.com/some-user/{PERSONAL_PROJECT}.git")
        identity_file = root / "identity.local.json"
        identity_file.write_text(json.dumps(IDENTITY))
        subscription = root / ".codex"
        subscription.mkdir()
        (subscription / "auth.json").write_text(json.dumps({
            "auth_mode": "chatgpt", "tokens": {"access_token": "fixture-only"}}))
        dirs = {"work": work, "personal": personal}

        # A shared-account route in the PERSONAL root reaches every repo the root's `match` hits, and a
        # WORK repo under the same folder must never pick it up. The fixture root is named in the
        # main identity overlay, so this test needs no real machine registry.
        _write_root(root / "registry-personal", {"boundary": "personal", "match": ["dev/vs-code-projects/"]},
                    {"linear": {"provider": "linear", "scope": "shared-account", "routes": [
                        {"id": "linear-api", "name": "linear-api", "kind": "api",
                         "readOnly": False, "gated": False}]}})
        identity_file.write_text(json.dumps({**IDENTITY, "connectorRoots": {
            "personal": str(root / "registry-personal")}}))
        shared_personal = root / "dev" / "vs-code-projects" / "some-personal-app"
        shared_work = root / "dev" / "vs-code-projects" / "some-work-app"
        _init_repo(shared_personal, "https://github.com/some-user/some-personal-app.git")
        _init_repo(shared_work, f"https://github.com/{WORK_ORG_MATCH}/some-work-app.git")

        failures = []
        for name, boundary, cmd in MUST_FIRE:
            if not fires(dirs[boundary], identity_file, cmd):
                failures.append(f"SHOULD HAVE BLOCKED ({name}): {cmd}")
        for name, boundary, cmd in MUST_NOT_FIRE:
            if fires(dirs[boundary], identity_file, cmd):
                failures.append(f"FALSE POSITIVE ({name}): {cmd}")
        for field in ("workEmail", "personalEmail", "personalCloudProject", "workCloudProjects"):  # a line break in one moves no other
            value = [p + "\n" for p in WORK_PROJECTS] if field == "workCloudProjects" else IDENTITY[field] + "\n"
            odd = root / "identity-line-break.json"
            odd.write_text(json.dumps({**IDENTITY, field: value}))
            for boundary, cmd in (("personal", f"gcloud config set project {WORK_PROJECTS[0]}"), ("work", f"cat ~/dev/{PERSONAL_PROJECT}/x")):
                if not fires(dirs[boundary], odd, cmd):
                    failures.append(f"SHOULD HAVE BLOCKED (a line break in {field}, {boundary} repo): {cmd}")
        for i, (name, manifests, work_fires, personal_fires) in enumerate(PAL_SCENARIOS):
            identity = _home_with(root, f"pal-{i}", manifests)
            for boundary, expected in (("work", work_fires), ("personal", personal_fires)):
                if fires(dirs[boundary], identity, "", "mcp__pal__codereview") != expected:
                    failures.append(f"pal in a {boundary} repo: {name} (expected "
                                    f"{'a block' if expected else 'no block'})")
        # Fail closed without jq: the boundary lookup comes back empty, so even a declared pal is denied.
        no_jq_bin = root / "no-jq-bin"
        no_jq_bin.mkdir()
        for tool_name in ("git", "grep", "sed", "sort", "wc", "tr", "head", "cat", "dirname"):
            real = shutil.which(tool_name)
            if real:
                (no_jq_bin / tool_name).symlink_to(real)
        declared = _home_with(root, "pal-nojq", {"work": _root("work", _pal())})
        if not fires(work, declared, "", "mcp__pal__codereview", path=str(no_jq_bin)):
            failures.append("SHOULD HAVE BLOCKED declared pal when jq is missing")
        # The write policy comes through the loader too: a read-only route blocks its write tools only.
        readonly = _home_with(root, "readonly-route", {"work": (
            {"boundary": "work", "match": [WORK_ORG_MATCH]},
            {"dbx": {"provider": "dbx", "scope": "shared-account", "routes": [
                {"id": "dbx", "name": "dbx", "kind": "mcp-http", "readOnly": True}]}})})
        if not fires(work, readonly, "", "mcp__dbx__update_row"):
            failures.append("SHOULD HAVE BLOCKED a write tool on a readOnly registry route")
        if fires(work, readonly, "", "mcp__dbx__list_rows"):
            failures.append("FALSE POSITIVE: a read tool blocked on a readOnly registry route")
        # A route's quietWindow denies its MCP tools (reads included) inside the window only, and only
        # the tools it lists; a route with no window never sees a change.
        quiet = _home_with(root, "quiet-route", {"work": (
            {"boundary": "work", "match": [WORK_ORG_MATCH]},
            {"dbq": {"provider": "dbq", "scope": "shared-account", "routes": [
                {"id": "dbq", "name": "dbq", "kind": "mcp-http", "readOnly": True,
                 "quietWindow": {"minutes": [20, 35], "reason": "the hourly monitor sweeps then",
                                 "tools": ["execute_sql", "list_tables"], "hosts": ["api.dbq.example"],
                                 "clis": ["supabase"]},
                 "secret": {"path": "~/.config/keys/dbq.env", "var": ["DBQ_ACCESS_TOKEN"]}}]},
             "dbx": {"provider": "dbx", "scope": "shared-account", "routes": [
                 {"id": "dbx", "name": "dbx", "kind": "mcp-http"}]}})})
        inside, outside = "2026-11-20T21:25:00Z", "2026-11-20T21:36:00Z"
        quiet_cases = [
            ("a read tool inside its route's quiet window", "mcp__dbq__execute_sql", inside, True),
            ("a second listed tool inside the window", "mcp__dbq__list_tables", inside, True),
            ("the same tool after the window ends", "mcp__dbq__execute_sql", outside, False),
            ("an unlisted tool inside the window", "mcp__dbq__search_docs", inside, False),
            ("a route with no window inside the minutes", "mcp__dbx__list_rows", inside, False),
        ]
        for name, tool_name, now, expected in quiet_cases:
            if fires(work, quiet, "", tool_name, now=now) != expected:
                failures.append(("SHOULD HAVE BLOCKED " if expected else "FALSE POSITIVE: ") + name)
        # Every shell route to the provider is covered too (the fix for a production logs-API curl at :34
        # inside a project's quiet window, which only the MCP tool was guarded against).
        logs = "curl -s https://api.dbq.example/v1/projects/abc/analytics/endpoints/logs.all"
        shell_cases = [
            ("a logs-API curl inside the window", logs, inside, True),
            ("the same curl after the window ends", logs, "2026-11-20T21:40:00Z", False),
            ("the provider CLI inside the window", "supabase functions logs --project-ref abc", inside, True),
            ("a script reading the route's key variable", "DBQ_ACCESS_TOKEN=$(cat k) node read-logs.mjs", inside, True),
            ("connector_registry.py run, which enforces the window itself",
             "python3 ~/.agents/bin/connector_registry.py run dbq dbq --wait -- node read-logs.mjs", inside, False),
            ("an unrelated curl inside the window", "curl -s https://example.com/status", inside, False),
            ("offline search naming the backend", "rg 'https://api.dbq.example' src", inside, False),
            ("offline git diff naming the backend", "git diff -- 'https://api.dbq.example'", inside, False),
            ("offline Python text", '''python3 -c "print('https://api.dbq.example')"''', inside, False),
            ("offline Python heredoc", "python3 - <<'PY'\nprint('https://api.dbq.example')\nPY", inside, False),
            ("a network call on a later line", "rg api.dbq.example src\n" + logs, inside, True),
            ("a network call after an offline search", "rg api.dbq.example src; " + logs, inside, True),
            ("a network substitution in output", 'printf "%s" "$(' + logs + ')"', inside, True),
            ("registry run cannot exempt a sibling network call",
             "python3 connector_registry.py run dbq dbq --wait -- true; " + logs, inside, True),
            ("offline pipeline stays offline", "rg https://api.dbq.example source | head -n 5", inside, False),
            ("piped shell receives the producer's host", "printf 'curl https://api.dbq.example' | bash", inside, True),
            ("xargs receives the producer's host", "printf '%s\\n' https://api.dbq.example | xargs curl", inside, True),
            ("ripgrep preprocessor executes the host call", "rg --pre 'curl https://api.dbq.example' source", inside, True),
            ("git external diff executes the host call",
             "GIT_EXTERNAL_DIFF='curl https://api.dbq.example' git diff --ext-diff", inside, True),
            # The window guards the production project, not the key's name (the fix for a local-stack
            # diagnostic, a notes write and a launcher edit refused at :2x UTC with no request to prod).
            ("a local-stack read naming the key variable",
             "DBQ_ACCESS_TOKEN=$(supabase status -o env | sed -n 's/^SERVICE_ROLE_KEY=//p') "
             'curl -s -H "apikey: $DBQ_ACCESS_TOKEN" http://127.0.0.1:54321/rest/v1/runs', inside, False),
            ("the provider CLI on the local stack", "supabase start && supabase db reset", inside, False),
            ("a notes write quoting the key variable",
             "cat >> .context/notes.md <<'EOF'\n- refused DBQ_ACCESS_TOKEN=$(cat k) for api.dbq.example\nEOF",
             inside, False),
            ("a launcher-script edit containing the key variable",
             """sed -i '' 's/^export DBQ_ACCESS_TOKEN=.*/export DBQ_ACCESS_TOKEN="${DBQ_ACCESS_TOKEN:-}"/' launch.sh""",
             inside, False),
            ("an env-prefixed curl to the production project",
             'DBQ_ACCESS_TOKEN=$(cat k) curl -s -H "Authorization: Bearer $DBQ_ACCESS_TOKEN" '
             "https://abcd.api.dbq.example/v1/projects/abcd/logs", inside, True),
            ("a local read chained to a production read",
             'curl -H "apikey: $DBQ_ACCESS_TOKEN" http://127.0.0.1:54321/x; curl https://api.dbq.example/v1',
             inside, True),
            ("the provider CLI against the linked project", "supabase db reset --linked", inside, True),
            ("a written script run against production",
             "cat > s.sh <<'EOF'\ncurl https://api.dbq.example/v1\nEOF\nbash s.sh", inside, True),
        ]
        for name, command, now, expected in shell_cases:
            if fires(work, quiet, command, now=now) != expected:
                failures.append(("SHOULD HAVE BLOCKED " if expected else "FALSE POSITIVE: ") + name)
        # File tools carry no request at all, whatever text they hold.
        for file_tool in ("Write", "Edit"):
            shell_cases.append((file_tool, "", inside, False))
            if fires(work, quiet, "DBQ_ACCESS_TOKEN=$(cat k) curl https://api.dbq.example", tool=file_tool, now=inside):
                failures.append("FALSE POSITIVE: a %s naming the key variable and host" % file_tool)
        payload = json.dumps({"tool_name": "mcp__dbq__execute_sql", "tool_input": {}})
        reason = subprocess.run(["/bin/bash", str(GUARD)], input=payload, capture_output=True, text=True, env={
            **os.environ, "CLAUDE_PROJECT_DIR": str(work), "AGENT_IDENTITY_FILE": str(quiet),
            "HOME": str(quiet.parent), "AGENT_QUIET_NOW": inside}).stdout
        if "Wait until :36 UTC" not in reason or "the hourly monitor sweeps then" not in reason:
            failures.append("the quiet-window deny does not name the resume minute and the reason: " + reason[:300])
        if not fires(shared_work, identity_file, "", "mcp__linear-api__create_issue"):
            failures.append("SHOULD HAVE BLOCKED personal-shared linear-api in a WORK repo")
        if fires(shared_personal, identity_file, "", "mcp__linear-api__create_issue"):
            failures.append(
                "FALSE POSITIVE: personal-shared linear-api blocked in a PERSONAL repo under dev/vs-code-projects/")
        failures += profile_failures(root)

    quiet_count = len(quiet_cases) + len(shell_cases) + 1
    total = len(MUST_FIRE) + len(MUST_NOT_FIRE) + 2 * len(PAL_SCENARIOS) + 5 + quiet_count + len(PROFILE_CASES)
    for f in failures:
        print(f"FAIL  {f}")
    print(f"\n{total - len(failures)} pass / {len(failures)} fail "
          f"(MUST_FIRE {len(MUST_FIRE)}, MUST_NOT_FIRE {len(MUST_NOT_FIRE)}, "
          f"pal scenarios {len(PAL_SCENARIOS)} x 2, jq-missing, read-only route and shared-linear cases 5, "
          f"quiet-window cases {quiet_count}, profile cases {len(PROFILE_CASES)})")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
