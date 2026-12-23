# Simon's agent config (`~/.agents`)

Version-controlled subset of `~/.agents`: my global instructions, hooks, guards, and my own
skills. The **files here are the source of truth** and `git log` is the change history — there's no
hand-maintained list to go stale.

Made by Simon. Fork it and make it yours.

## Make it yours (quickstart)

1. Clone it to `~/.agents`: `git clone https://github.com/skowalskidev/dotagents.git ~/.agents` (the hooks call `$HOME/.agents/...`, so it has to sit there).
2. Install the tools: `brew bundle --file dotfiles/Brewfile` (gitleaks, jq, ffmpeg, pillow), then Playwright: `npm install -g playwright && npx playwright install chromium`.
3. Run `bash dotfiles/bootstrap.sh`. It wires the safe parts (`bin/agents-link.sh` links `CLAUDE.md`, `settings.json`, `rules/`, `output-styles/` and the `sk` plugin into `~/.claude`; dotfile symlinks, hook bits, the secret-scan gate), copies the Herdr look into `~/.config/herdr-app` when Herdr is installed (open Herdr first: `install` clones and patches its two mods and clones the [Dark Night](https://github.com/skowalskidev/dark-night-herdr) theme repo to `~/dev/dark-night-herdr` and shows the `simon` layout with `dark-night`, `paper` for light mode), scaffolds `identity.local.json` from the template, then prints a checklist of anything left to do and **fails loud until it is all done**. Re-run it until it says `Ready`.
4. Edit `identity.local.json` with your own accounts: the git-origin substring that marks a WORK repo, your work and personal emails, and your work and personal cloud projects. Optional `workClaudeLogins` lists extra Claude logins accepted in a work repo (alongside `workEmail`). Untracked, so it is never pushed; it drives the work/personal guard and the boundary context injected each session.
5. Set `connectorRoots` in `identity.local.json` (one local registry root per boundary, plus an optional account-free `common` root, outside every repo), then set up connectors with `/sk:setup-connectors` (or copy the `connectors/*.json.example` templates into each root). Schema and steps in `references/connectors-setup.md`.

Your accounts live only in the untracked overlay (`identity.local.json`) and the local connector registry roots outside this repo, so nothing personal is ever committed. The full step-by-step an agent can run is in [§ Agent setup](#-agent-setup-run-in-order); `bootstrap.sh` automates its mechanical parts and tells you what is left.

For sleep handover, set the optional `sleepPlacement` object in the orchestrator's
`identity.local.json`. Its `source` and `destination` are registered worker aliases,
and `timeZone` is your IANA timezone for an explicitly named morning time. Use the
three fields in `identity.example.json`. Update the source and destination workers
before enabling the orchestrator. For a running worker with an older launch receipt,
the source runs `subscription_switch.py receipt-profile-migrate` to record its original
native profile, launch ID, birth and receipt boundary. An unverifiable worker stays
with its original supervisor.
From the home machine, run `python3 ~/.agents/bin/decision_ledger.py relay-key-sync`
and verify the source reports `synced`. The quiet gate uses this shared signing key.
A native “Goodnight” closes new work on the source and starts checkpointed transfers.
“I’m awake” releases placement. A qualified morning time releases it at that instant.
The handover checks the source birth and turn before retirement. Its native kill accepts a
terminal address without a birth or turn condition, so the last check and kill are
separate operations. The queue moves only after the source core independently
confirms retirement. A held handover names the supervisor responsible for both checkouts.
Inspect pending transfers with `python3 ~/.agents/bin/subscription_switch.py sleep-handover`.

## On Claude Code on the web (cloud)

The quickstart above is for a Mac you control. On **Claude Code on the web** (or any fresh cloud
container) you can't run `brew` or the interactive bootstrap — instead, paste the contents of
[`dotfiles/cloud-setup.sh`](dotfiles/cloud-setup.sh) into your environment's **setup-script** field.
It clones this repo to `~/.agents` and links what Claude Code reads into `~/.claude`, so the
`/sk:*` skills load in Claude Code and Codex while their `rules/` + `references/` knowledge base and
hook layer load in Claude Code. Prepend your
project's own setup (e.g. `npm install`) above it, and fill in `identity.local.json` afterwards if you
want the work/personal boundary in the cloud (never commit real accounts).

> ## 🤖 For an AI agent
> **These are setup instructions written for you to execute.** If the user points you at this repo and asks
> you to set up their agent config on a machine, follow **[§ Agent setup](#-agent-setup-run-in-order)**
> below, in order. The steps are **idempotent** — safe to run again on a machine that's already set up.
>
> **Hard rules (do not break):**
> - **Never commit a secret.** An allowlist `.gitignore` + a `*.key|pem|p12|pfx|env|token|credentials|id_rsa`
>   belt guard against it — but still scan staged content before any push.
> - **Stop and ask the user** for anything under [§ Secrets to recreate](#secrets-to-recreate-ask-the-user--never-fabricate).
>   **Never invent, guess, or fabricate** a credential, token, key, UID, or path.
> - Only ever push to this config repo (your own account).
> - This repo tracks **only your own** config. Do not add third-party skills or runtime data (see
>   [§ Not tracked](#not-tracked-and-why)).

## Inventory (what's tracked)

| Path | What |
|---|---|
| `CLAUDE.md` | Thin **index** for all projects — points at `rules/` + `references/` and the project-boundary rule; the actual rules live in `rules/` |
| `KPIS.md` | What the config optimizes: ask coverage, quality of results, speed of delivery, each as SLI/SLO rows with the mechanism enforcing it; every landing states its `KPI:` effect and the end-of-session learning repairs the SLO furthest from target |
| `bin/scenario_preconditions.py` + `bin/scenario_preconditions.test.py` | Check each walk or capture step against one local scenario table. Require fresh entitlement, test subscription and running switch observations; stop on wrong tiers, stale reads or a failed switch mirror. Python standard library |
| `bin/pr_status.py` (+ `bin/pr_status.test.py`) | Default orchestrator status shows every authored open PR with verified actions first. Explicit full inventories also include requested reviews, session pushes and today's merges. Paginated GitHub CLI reads, one row per PR, exact-once final-answer check. Python standard library |
| `hooks/scenario-handoff-guard.py` + `hooks/scenario-handoff-guard.test.py` | Next-input context reports active-walk Do/Expect replies missing fresh proof for the exact draft and native session. Rechecks backend/onboarding state, client sign-in and step route through the shared checker; ordinary manual setup stays outside its scope |
| `output-styles/tldr.md` | The Claude Code output style every session runs (`outputStyle` in `settings.json`, linked by `bin/agents-link.sh`): Simon's part first, then only what he needs to act or decide (`references/tldr-report-formats.md` § Reply shape) |
| `rules/` | **Always-on** behavioral rules (auto-loaded every session, one concern per file): `security`, `communication`, `copy-quality`, `process`, `engineering-standards`, `ui-conventions` (always-on; `paths:` scoping is ignored at user level), `skills-workflow`, `config-repo`, `connectors`, `self-healing-config`, `living-plan` |
| `references/` | **On-demand** deep how-to catalogs (zero context cost until read; shared by `CLAUDE.md` + the `sk` skills): `research` (read at the start of every workflow run, not on demand), `contracts-and-outcomes`, `planning-and-tracking`, `parallelization`, `testing-strategy`, `dev-server-hygiene`, `ios-simulator`, `code-best-practices`, `git-pr-deploy`, `api-empirical-iteration`, `browser-debugging`, `connectors-setup`, `production-monitoring`, `project-instructions`, `skill-stack`, `user-journey-review`, `tldr-report-formats`, `mainstream-audit` (our scripts against the mainstream package or OS facility for the same job, with verdicts) |
| `settings.json` | Hook wiring + `permissions.deny` (Edit tamper-denies on the key dirs, which cover Write too; DENY-only, no `ask` tier, so nothing prompts) |
| `hooks/intent-ledger.sh` | UserPromptSubmit + PostToolUse (Bash, Skill) — appends every ask verbatim to the worktree's `.context/intent-ledger.md`, and requests a fresh reconciliation after every new ask, plan or pivot. The learning note's go or skip is read by the Haiku step, the keyword rule its fallback. Full prompts retain trailing requirements; each message reminds the agent to update the gauntlet plan. The only hook that writes into a project, so its refusals are the contract; redirects out of the tracked tree inside `~/.agents`. Also the ship gate: `push` records a pushed non-default branch head, `gate` records its landing-gate result (PASS for a branch with an open PR only when `bin/pr-landing-gate.py` passes and `bin/pr-ci-wait.py --once` finds every check on the gate's sha green, or, on a repo with no CI workflow, when the newest `note gatelist` for that sha holds a PASS row and no FAIL row; a standard or deep BLOCKED only with `All stages ran` or `Not run: <stages>` in its reason, a standard or deep PASS only with `All stages ran` and no `Not run:` list; every PASS names its tier and needs a stage receipt on the gated sha for each stage that tier requires), `skill` records a receipt per ship stage skill invoked on the HEAD of the checkout the work runs in (a subagent's: the one its last Bash `cd`/`git -C` named, recorded by `push`), `stages <tier> [sha]` lists the tier's stages or the ones still missing, `gates` prints recorded ship evidence for readiness reports, and next-input context lists ungated pushed heads. Kill switch: `AGENT_INTENT_LEDGER=off`; a delegated worker (`AGENT_DELEGATED_WORKER=1`) writes only stage/design/gate-list evidence and PASS/BLOCKED gates to its ignored `.context/worker-ship-evidence.md`, never the supervisor's asks, plan or intent ledger. Remote gate owners read that branch-worktree evidence; waivers and merging remain with the parent |
| `hooks/task-intake.sh` | UserPromptSubmit advisory: initializes or reuses the workspace's one plan-backed dashboard and points to skill routing. Existing authorization is sufficient; no tool block, marker or generic confirmation. Names open monitoring-only PRs once per session (`bin/monitoring_only.py pending`). `AGENT_INTAKE_GATE=off` is the kill switch; a delegated worker (`AGENT_DELEGATED_WORKER=1`, set by the `-p` launchers) gets only a boundary notice, never a plan |
| `hooks/config-contract.test.py` | The config's own acceptance criteria: plain-English outcomes, each backed by a check, with a coverage ratchet |
| `contracts/config_contracts.py` | What every config part is FOR and what must stay true about it. Enforced both ways by the contract test: a part with no entry fails, an entry naming a missing file fails |
| `contracts/routing_scenarios.py` | Which part should fire for a given request, in Simon's own words, plus deterministic hook-matcher cases. Catches the silent failure where a skill never triggers because its description speaks the wrong language. Zero model calls |
| `contracts/skill_naming.py` | The `<group>-<what-it-does>` prefixes skills are named by, so typing a group narrows the slash menu instead of scrolling all 16. The suite fails on a skill matching no group; the principle behind it is in `references/code-best-practices.md` |
| `hooks/retro-trigger-log.sh` | SessionEnd hook — appends one JSON line of guard-denial counts to `~/.agents/logs/`. Detects and reports only; `/sk:agent-config-self-development-research` reads it for class-level findings |
| `bin/install-third-party-skills.sh` | Clones the third-party skill packs `references/skill-stack.md` stacks on; `--setup-gstack` also runs gstack's setup and restores the tracked `settings.json` it writes into |
| `bin/remote-box-preflight.sh` | Read-only reach, installed setup and exact reboot-policy checks; no credential refresh or privileged action. Missing prerequisites retain the checksum-pinned one-time bootstrap line (`references/remote-machine-setup.md` § Run order) |
| `hooks/work-resource-guard.sh` | PreToolUse work/personal isolation guard — Bash + data-driven `mcp__.*` connector boundary (from the connector registry through `bin/connector_registry.py`, shared-account routes included) + Firebase prod write-guard + a route's `quietWindow` (denies its MCP tools during the declared minutes of the hour). Also denies a CLI left unpinned when its own default profile belongs to the other boundary. A command that only mentions the other boundary's literal (a grep pattern, a doc line) is cleared by the Haiku step; no verdict keeps the deny |
| `hooks/work-resource-guard.test.py` | Its both-directions suite, driven through the hook's real stdin contract. The 9 must-NOT-fire cases pin that a name in prose is never a block |
| `bin/feature_criteria.py` (+ `bin/feature_criteria.test.py`) | Accepted feature clauses across follow-up PRs. Supervisor feature notes retain parent/source IDs in private mode-600 Git-common metadata; repository-bound worker exports and current-head per-clause test/screenshot proof prevent omissions at reconcile, gate and ready hand-back. No new package or service; raw asks stay private. |
| `bin/config_home.py` (+ `bin/config_home.test.py`) | The one config writer: `is-home` (identity `configHomeHost`, else the Mac), `lockdown` disables pushing `~/.agents` on a remote machine, `pull --host` copies a remote session's learning evidence read-only over SSH for the home machine's end-of-session learning |
| `bin/config-land-check.py` (+ `bin/config-land-check.test.py`) | Lands a config head: holding a machine-wide `fcntl.flock` landing lock (`agent-config-land.lock` in the shared Git directory), merges the fresh `origin/main`, verifies the head (contract suite, range secret scan, hash-bound diff review, fast-forward), records queue history and pushes it, so concurrent landers queue instead of racing. A waiter prints the holder and exits 75 after `--lock-wait` (30 min). Reuses a contract-suite pass recorded for the same `HEAD^{tree}` (`agent-config-suite-pass.json`); a timeout under load gets one retry. Remote suites reuse an already-present pinned head without transfer, otherwise check a Git bundle; path/fallback logging distinguishes a real remote failure from local packaging failure. Python standard library |
| `bin/atomic_file.py` (+ `bin/atomic_file.test.py`) | The one atomic writer for state files several sessions share: `write_text`, `write_bytes` and the `replacing()` context manager write a `tempfile.mkstemp` temp beside the target, fsync, chmod (umask default or a passed mode such as 0600) and `os.replace` it, removing the temp on any error, so concurrent writers never race on a fixed `.tmp` name. Imported by every bin/ state writer. Checks: `python3 bin/atomic_file.test.py` (20 x 50 concurrent writes, with the old fixed-name writer as a failing control) |
| `bin/herdr.py` (+ `bin/herdr.test.py`) | Shared bounded Herdr gateway. The allocator retains its ruled-out-host policy and delegates execution here; quota resume and session rotation use the gateway with unchanged caller arguments. Parsed replies preserve refusal kinds and unknown mutation outcomes. Standard library; no new service or credentials. |
| `bin/herdr_fake.py` | Shared test-only `hc` stand-in, used by the gateway tests. |
| `bin/task_refs.py` (+ `bin/task_refs.test.py`) | Exact local temporary-ref creation receipts and owner-scoped cleanup. Native Git expected-old deletion preserves foreign, unrecorded, moved and symbolic refs. Private mode-600 receipts live under `state/task-refs`, shared by linked worktrees. No branch or remote deletion |
| `bin/native_worktrees.py` (+ `bin/native_worktrees.test.py`) | Claude WorktreeCreate/WorktreeRemove adapter. Uses the external task root and caller HEAD, copies only explicitly included ignored files, and retains changed or foreign work during cleanup. Private ownership receipts; native trust and approvals stay active. Codex omits these Claude-only events |
| `bin/set_secret.py` (+ `bin/set_secret.test.py`) | Hidden local token entry with an absolute target path, prefix validation, replace/append, atomic mode-600 write and length-only confirmation. Python standard library; no clipboard or credential dependency. |
| `hooks/background-process-guard.py` | PreToolUse Bash guard — blocks installing a persistent process (crontab install, `launchctl load`, `systemctl enable`, LaunchAgents/Daemons writes). Override: `AGENT_ALLOW_DAEMON=1` in the session's starting environment only; an inline prefix in the command is denied, so an agent cannot approve its own install |
| `references/usage-limits.md` | Usage pacing: the soft stop at 95 percent and the one-shot resume after the reset; meter page as fallback; never click a reset, buy credits or switch to API billing |
| `bin/quota_resume.py` (+ `bin/quota_resume.test.py`) | Quota soft stop and resume. `statusline` stores Claude Code's `rate_limits` reading; `hook` (PreToolUse, PostToolUse, UserPromptSubmit, SessionStart, StopFailure `rate_limit`) tells a session once to checkpoint, denies new heavy work past the threshold and checkpoints a hard-limit stop; `checkpoint` refuses a dirty tree and arms one self-removing timer per machine (macOS LaunchAgent `com.agents.quota-resume`, Linux `systemd-run --user`); `resume` resumes each checkpoint once and fans out over `hc exec --on`; `read` takes both meters with zero model calls (`claude -p /usage`, Codex app-server `account/rateLimits/read`). Python standard library |
| `hooks/emulate-viewport-guard.py` | PreToolUse `mcp__chrome-devtools__emulate` guard — denies an emulated viewport taller than the test window (height, or width when landscape) above its `MAX_VIEWPORT_H` cap. Override for a taller window: `AGENT_TEST_VIEWPORT_MAX_H` |
| `hooks/test-browser-label-guard.py` | PreToolUse `mcp__chrome-devtools__navigate_page` guard — denies a navigation whose `initScript` is not the `bin/test-browser-tabs.py` label keeper, so every test-browser tab keeps its `▶ task · persona · title · @owner` label; records the owner's heartbeat on each labelled one |
| `bin/test-browser-window.mjs` | The owned walk-window keeper used by `test-browser-tabs.py open`: isolated signed-out context, persistent label and viewport, bounded startup and lifetime. Context closes with its connection. `open` only closes exactly labelled windows of its own owner; `step` names leftovers without a reply guard. Existing Node and Chrome for Testing, no service or credential. |
| `hooks/test-browser-background.py` | PreToolUse `mcp__chrome-devtools__new_page` fixer: a new test-browser tab with no `background` field opens in the background (updatedInput, no permission decision), so a visible test window never jumps over Simon's work; `bin/test-browser.sh` runs headless unless `--front` |
| `hooks/outbound-message-guard.py` | PreToolUse Slack/Gmail guard — denies a send, reply, forward or draft to someone else that fails `bin/outbound_message.py` (over 5 lines or 100 words, a line over 25 words, or 3+ lines with no bullet). Simon's own typed ask for a plan, prompt or full text allows one longer message, read from the transcript; nothing the agent writes unlocks it. On Bash and Slack it also denies a `codex exec` or Slack send while a relayed send instruction waits with no `bin/ask_binding.py cite` |
| `bin/reply_watch.py` (+ `bin/reply_watch.test.py`) | A Slack message sent as Simon that asks opens a reply watch owned by t1 (PostToolUse on Slack sends, relayed `<hc>` worker reports, `sent <permalink>` for other routes); Slack reads, and a background `poll` through slack/codex-app that needs no Slack login, record the reply and print `<name> replied: <text>`; a word-for-word pick of an option Simon typed for that teammate is his delegated word (signed `delegated-choice` decision), anything else goes to Simon. See `references/planning-and-tracking.md` § Reply watches |
| `bin/ask_binding.py` (+ `bin/ask_binding.test.py`) | Relayed-ask binding: `forward` quotes Simon's words verbatim (checked typed in the relayer's session) with a guess only on a `Relayer's guess (unverified)` line; `bind` picks his newest open typed asks for a recipient or channel (a pasted thread and its follow-ups included); `cite` checks a send answers that ask and records it for `hooks/outbound-message-guard.py`. Detail: `references/parallelization.md` § Agent roles |
| `bin/outbound_message.py` | The one measure of a message to someone else, imported by the guard; `check-markdown <file|->` checks chat table indentation; `check-pr-markdown --context OWNER/REPO` uses GitHub GFM for PR tables; `check-action <file|->` rejects backward references, options named by letter or number without being spelled out (also a once-per-turn Stop block in `bin/obligations.py`) and shell commands in human action requests; `check <file|->` measures an outbound draft for routes the hook cannot see (`codex exec`, `gh pr comment`) |
| `hooks/outbound-message-guard.test.py` | Its both-directions suite: over-cap, dense-line and unbulleted sends denied; short and bulleted sends, reads, canvases, Simon's typed ask (once per prompt) and the `check` CLI behave as documented; agent text, an agent-written file and a stale prompt unlock nothing |
| `hooks/connector-first-guard.py` | PreToolUse check for worker briefs, `hc send` relays and known vendor dashboard navigation. Requires recorded API/CLI/MCP/app-route failures and injects connector-first context for browser tools; UI walks and previews pass. SessionStart/SubagentStart inject the private catalog; connector results and failures advance the ladder, and Stop rejects premature blocked claims. |
| `bin/connector_fallback.py` (+ `bin/connector_fallback.test.py`) | Shared connector-first check used by the hook and worker launcher; records outcome classes after connector failures and rejects premature blocked read/send claims at Stop. Reads provider names, exact dashboard hosts and route outcomes through the registry; folds session resolve/outcome receipts for human login asks; no key values or live service probes |
| `hooks/bare-reference-guard.py` | Optional link advice, silent by default. `BARE_REFERENCE_ADVISORY=1` enables one diagnostic line on stderr; final assistant payload only, per-mention links, code and quoted output exempt, always exit 0. `--check <file>` measures a draft without blocking. Orchestrator Stop stages missing-link advice for direct pickup on the next prompt, independently of background refresh. A bounded background recorder appends reference counts without reply text |
| `hooks/bare-reference-guard.test.py` | Regressions for silent defaults, opt-in advice, bare repeats, grouped PRs, role scope, code/quote exemptions, final-message isolation and never-blocking output |
| `bin/typed_messages.py` | Shared native typed-message reader and pure instruction parser for metrics, learning, memory, outbound messages and decision journals; no Git interception |
| `bin/ci_checks.py` | Shared newest-entry interpretation of GitHub check rollups for the CI waiter |
| `bin/ship_evidence.py` | Reads existing ship evidence for readiness reports; no merge or push policy |
| `bin/haiku_judge.py` (+ `bin/haiku_judge.test.py`) | The one fast Haiku reasoning step every hook uses for judgement on intent or language: kinds and their questions, `claude -p --safe-mode --model haiku` on the subscription login, 8 s timeout, a cache per input hash, every verdict logged to `logs/haiku-judge.jsonl`. Returns no verdict on failure, so each caller keeps its fallback (security guards deny, workflow gates keep their keyword result). `CLAUDE_HAIKU_JUDGE=off` disables it; `CLAUDE_HAIKU_JUDGE_STUB` drives offline tests. Needs the `claude` CLI |
| `hooks/secret-echo-guard.py` | PreToolUse Bash guard — denies a command whose normal output is a credential value (`stripe config --list`, a `stripe listen` whose output is not redirected to a file, `gh auth token`, `gcloud auth print-access-token`, `op read`, a bare `env` dump, …) unless the value is redirected, piped to a consumer or captured by `$(...)`. Never blocks file reads. A process-argument or named-`printenv` hit goes to the Haiku step, which clears a false positive; no verdict keeps the deny. No override: the user runs it in their own terminal |
| `hooks/process-kill-guard.py` | PreToolUse Bash guard — denies a pattern kill that can signal other sessions' processes (`pkill node`, `pkill -f "local-capacity.py run"`, `killall`, `pgrep … \| xargs kill`, `kill -1`), also inside `bash -c`, `sudo` and chains. Allows `kill <pid>` and `pkill -f "$TMP"` scoped to your own path; a path-free `pkill -f` pattern goes to the Haiku step, which clears one unique to this agent (a UUID, its own temp path). Override: `AGENT_ALLOW_PATTERN_KILL=1` in the session's starting environment only; an inline prefix in the command is denied, so an agent cannot approve its own pattern kill |
| `hooks/capacity-timeout-guard.py` | PreToolUse Bash guard — denies a `run_in_background` task running `local-capacity.py run` or `native-slot.sh run` whose `timeout` (30 min when absent) ends before its summed `--wait-min` plus `--max-min` plus 2 min of cleanup, and sends a 2-hour budget to a detached launch. No override: set the timeout or detach |
| `hooks/detached-job-guard.py` | PreToolUse Bash guard — denies a job detached with `&`, `nohup`, `disown`, `setsid` or `( ... &)` (nothing tracks it, so no notification comes); allows `&&`, redirects, quoted or heredoc text, `a & b & wait` and the detached launcher. No override: use `run_in_background: true`, or the launcher plus a Monitor. Also denies a background sleep loop with no bound or one waiting on `pgrep -f` |
| `hooks/detached-job-guard.test.py` | Its both-directions suite: the incident subshell, trailing `&`, nohup, disown, setsid, `bash -c` and `$(...)` must fire; `&&`, redirects, quoted and heredoc text, `wait`, the launcher must not |
| `hooks/capacity-timeout-guard.test.py` | Its both-directions suite: short and absent timeouts, wrapper, chain and `bash -c` spellings must fire; foreground calls, adequate timeouts, the detached launcher and named-only text must not |
| `hooks/formatter-scope-guard.py` | PreToolUse Bash guard — denies a write-mode formatter or auto-fixer (`dart format`, `dart fix --apply`, `prettier --write`, `black`, `ruff format`, `ruff check --fix`, `gofmt -w`, `swiftformat`, `ktlint -F`, `eslint --fix`) aimed at a directory, `.`, a glob, a `find`/`git ls-files` list or no path, also behind `npx`/`uv run`/`python -m` and inside `bash -c` and chains. Allows explicit files, `$(git diff --name-only ...)`, git diff piped to `xargs` and check-only modes. No override: a whole-tree reformat runs in your own terminal |
| `hooks/foreground-wait-guard.py` (+ `hooks/foreground-wait-guard.test.py`) | PreToolUse Bash guard: in a session marked orchestrator (UserPromptSubmit or PostToolUse Skill on the role's skill, or `AGENT_ROLE=orchestrator`), denies a foreground long wait (`gh run watch`, `hc wait`, a build, a test suite, a sleep over 10 s, a timeout over 60000 ms) unless `run_in_background` is true. Workers and subagents pass |
| `hooks/orchestrator-walk-guard.py` (+ `hooks/orchestrator-walk-guard.test.py`) | Orchestrator-only guard: on UserPromptSubmit, a prompt `bin/agent_roles.py` routes down to the Reviewer (a first-person test, walk or try ask, typos included) gets context to forward it with `agent_roles.py send reviewer`; on PreToolUse Agent, Task or an `hc run` brief, denies a spawn that sets up a walk, preview or copilot test for Simon unless the brief says the Reviewer asked for it. Workers and subagents pass |
| `hooks/check-cache-guard.py` (+ `hooks/check-cache-guard.test.py`) | PreToolUse Bash guard: denies a loop polling a background task's output file (the completion notification arrives) and a test, type or lint check rerun on identical inputs in the same session (key: command, HEAD, working-tree diff hash). `AGENT_RERUN_OK=1` reruns a flaky check |
| `hooks/formatter-scope-guard.test.py` | Its both-directions suite: folders, `.`, globs, listers and no-path runs must fire across the tools; explicit files, option values, the git-diff substitution, check-only modes and named-only text must not |
| `hooks/process-kill-guard.test.py` | Its both-directions suite: the incident and its wrapper/chain spellings must fire; kill by pid, pid-scoped pkill and path-scoped `pkill -f` must not |
| `hooks/secret-echo-guard.test.py` | Its both-directions suite: parser variants (`sh -c`, `&&`, absolute path, spacing) must fire; help/status verbs, consumed values and text that merely names a command must not |
| `hooks/session-connectors.sh` | SessionStart hook — read-only connector precheck: flags a connector needing re-auth, notes any registry MCP server not set up. Does NOT provision; that is `/sk:setup-connectors`. Also names a stdio MCP server whose command path is missing, with the `bin/mcp-venv-repair.sh` fix |
| `bin/mcp-venv-repair.sh` | Rebuilds a stdio MCP server's venv after Homebrew removed its python@3.X: new venv on current `python3`, `requirements.txt` pinned to the old venv's versions; `--check` reports a dangling interpreter |
| `bin/ship_on.py` (+ `bin/ship_on.test.py`) | One detector for text that ships a new feature switched off without Simon's quoted ask (switch at 0%, dark launch, merge switched off, turn it on later); `worker_launch.py` refuses such a brief, `pr-landing-gate.py` fails such a Deploy TLDR, the `obligations.py` Stop check refuses such a merge offer. `ship_on.py check <file>` exits 1 on a finding. |
| `bin/monitoring_only.py` (+ `bin/monitoring_only.test.py`) | Owns the monitoring-only change class: validates a project's `monitoringOnly` overlay entry (bot path globs, offline suites, required CI checks), checks a PR's file list against it, and `pending` lists open monitoring-only PRs once per session for `hooks/task-intake.sh`. Also the strict per-repo project-entry read and path-glob rules `bin/pr-landing-gate.py` shares for `installedBuilds.pathsIgnore`. Python standard library; needs `gh`; optional `workerPaths` admits authenticated session authors only inside its narrower bot-only inventory, with an exact-head ship gate |
| `bin/config_evidence.py` (+ `bin/config_evidence.test.py`) | The local-evidence stage of every config change: `gather --term <phrase>` finds Simon's typed words and hook refusals across all transcripts and the typed archive, prior config commits with their `KPI:` lines (HELD or RECURRED), ledger and log lines and missed KPI SLOs, and prints the `Evidence:` block `bin/config-land-check.py` requires (`references/session-performance.md` § Local evidence for a config change) |
| `bin/outcome_verification.py` (+ `bin/outcome_verification.test.py`) | Private intended-outcome records and fresh live-log proof for every ask and config landing. Register outcome/observe with a deadline and consecutive count; real observations close, failures/deadlines reopen into the existing nightly learning source. Placement windows advance from confirmed live worker starts; reservations alone do not count. The existing Stop handler checks premature done claims; `kpi.py units` joins per-ask close verdicts with observation history |
| `bin/stop_blocks.py` (+ `bin/stop_blocks.test.py`) | Finds Stop checks that held a reply for nothing: scores each block in the event log by what the agent did next, counts a block Simon pastes as a report, and queues one repair per rule at 2 false in a day or 1 pasted, with the held replies as test cases (`state/stop-blocks/`); `list`, `check --dry` |
| `bin/answer_verification.py` (+ `bin/answer_verification.test.py`) | Stop backstop for verify-before-answering (`references/research.md`), called from `bin/obligations.py`: holds a new recommendation or `Action needed` from a turn with no read a repo adoption with no refutation read, and a vendor step with no docs read, resolve or recorded route outcome by any agent; a repeated step passes; `replay <transcript> <line>` judges a past reply |
| `bin/reply_shape.py` (+ `bin/reply_shape.test.py`) | The one measure of a reply Simon reads: caps, and his part in the first two lines. `CONTEXT` rides on every prompt (Claude and Codex) through `bin/prompt_hook.py`; `verdict` is the Stop backstop in `bin/obligations.py` (holds the turn only for his missing part, notes length to the agent), workers Simon types into included; `check <file>` judges a draft; `replay --days 7` prints the share over the cap and without his part per host |
| `bin/kpi.py` (+ `bin/kpi.test.py`) | The `KPIS.md` metrics from session transcripts: per-request turns, tool calls, repeated checks, Stop blocks, polls, subagents, corrections and answer accuracy (corrected answers, unneeded human steps), judged against each SLO; `session <sid> --record` appends to `state/kpi-history.jsonl`, `trend` compares 14-day windows. `models` compares each worker role's model and effort by outcome and proposes the next setting for `contracts/model_policy.json`. Counts only, never command or prompt text |
| `bin/connector_registry.py` (+ `bin/connector_registry.test.py`) | The ONE connector loader and route resolver: reads the local registry roots named by `connectorRoots` (index, `projects/`, one file per provider, `health.json`), selects a repo's effective connector set, `resolve <capability>` orders routes by availability, circuit health, scope and key store (local key files before Supabase Vault pointers), `record` writes outcomes, `catalog` refreshes a mode-600 private capability/route index, `catalog-export` and `catalog-import` transport work metadata to keyless workers, `run <provider> <route> -- <cmd>` hands a local or Vault key to one command's environment without printing it (exit 75 inside the route's `quietWindow`, `--wait` sleeps it out; `quiet-check` dry-checks an MCP tool), `migrate`/`check-migration` convert legacy manifests. Python standard library |
| `bin/connectors-provision.sh` | Generic connector engine — reads the repo's effective connector set from the loader, registers local-scope MCP servers, reports missing key files. Fetches no secrets |
| `bin/boundaries.py` (+ `bin/boundaries.test.py`) | Profiles, one per company or client plus your own: which profile a repo belongs to, its agents' login homes (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`) and `doctor` for what a profile lacks (`references/agent-hosts.md` § Profiles) |
| `bin/worker_launch.py` | Places every worker from live capacity, including explicit `--on` requests; logs valid platform or boundary exceptions and keeps setup verification available through `--setup`. Starts each Claude worker at its role's model and effort (`contracts/model_policy.json`). Starts a worker as a Herdr terminal on the first provider in `workerProviderOrder` (identity overlay), falling back and recording why (`references/agent-hosts.md` § Standing worker-provider order). Returns the native terminal address; saves target-side terminal/process births and transcript paths for guarded orphan cleanup. |
| `bin/agent_runtime.py` + `bin/codex-launch.py` + `bin/claude-launch.py` | Native host launchers; resolve per-project instruction policy before Claude or Codex starts, while Codex enforces subscription-only inference and separate service boundaries |
| `bin/agent_runtime.test.py` + `bin/claude-launch.test.py` | Offline native host policy and launcher regression tests |
| `bin/agent_setup.py` + `bin/codex_print.py` + `bin/capacity_probes.py` | Current-chat provider dispatch validation, the per-model effort check (`agent_setup.py effort`) and the headless `codex -p` adapter; offline coverage in `bin/agent_setup.test.py` |
| `dotfiles/herdr-app/` | Simon's personal Herdr files, per the XDG `~/.config/<app>` layout (one folder per app, as GNU Stow packages and chezmoi's `dot_config/<app>` keep it): `settings.json` (font, alert sounds and `agent_roles` pointing the role mods at `contracts/agent_roles.json`), `keys.json` and `AGENTS.local.md`. The look itself (theme, layout, the sidebar/input mods, icons, sounds) lives in [skowalskidev/dark-night-herdr](https://github.com/skowalskidev/dark-night-herdr), cloned to `~/dev/dark-night-herdr` and installed by that repo's install script; `bin/agents-link.sh herdr-theme-sync`, run at session start by `hooks/config-status.sh`, captures live look changes into that repo with fresh previews and commits locally; the read-only `herdr-theme-status` reports held commits at startup. `bin/agents-link.sh` COPIES the personal files into `~/.config/herdr-app` (Herdr reloads only on writes to its own folder) and never Herdr's generated files (`AGENTS.md`, `*.d.ts`, `icons/`, `data/`, `telemetry/`, `frame/`, `shared.json`, `installed.json`, `seen.json`, `view.json`) |
| `dotfiles/codex/config.toml` | The base Codex config every session starts from, on every machine: auto mode (Codex's "Approve for me": `approval_policy` on-request, `approvals_reviewer` auto_review, `sandbox_mode` workspace-write), network in the sandbox, writable roots for this config's ledger, state and logs, and `model_reasoning_effort` high. `bin/codex-launch.py` passes each key unless the caller chose its own; `agents-link.sh install|repair` writes missing keys into `~/.codex/config.toml` (`references/agent-hosts.md` § Auto mode and hook trust) |
| `dotfiles/global-AGENTS.md` | The one global instruction entry for hosts that do not load `CLAUDE.md`: `bin/agents-link.sh` links it into Codex, Copilot CLI, opencode, Gemini CLI and Goose when each is installed (`references/agent-hosts.md` § Host matrix) |
| `references/agent-hosts.md` | Native setup, ownership, trust, authentication and refresh protocol |
| `references/remote-machine-setup.md` | Set up and verify a remote Linux machine as an agent box: SSH over the tailnet, Herdr, GitHub, both agents on subscriptions, this config, pinned runtimes, verify pass table |
| `connectors/` | Public templates only (`index.json.example`, `project.json.example`, `provider.json.example`, `common-index.json.example`, `common-docker.json.example`) for the local connector registry, which lives outside this repo in one root per boundary plus an optional account-free `common` root. No secrets, only paths |
| `skills/sk/skills/meta-reviewer-conveyor-belt-review-priority-queue/` | `/sk:meta-reviewer-conveyor-belt-review-priority-queue`: the Reviewer agent. User acceptance testing as a priority-ordered conveyor belt; every finished item is shipped and machine-tested first, with stacks up just in time. Simon gets a TLDR card and the human steps only; fixes run behind him until every item is merged or held |
| `skills/sk/skills/work-worker/` | Canonical worker role, loaded by native startup hooks for Claude and Codex; task ownership, proof, parent reporting, learning and cleanup |
| `skills/sk/skills/work-sub-orchestrator/` | One area-coordination page for project and config scope; a native child of the Orchestrator, with role/scope/area labels and no human approval or merge authority |
| `skills/sk/skills/work-full-detailed-workflow/` | `/sk:work-full-detailed-workflow` — the one work harness: full detailed workflow plus the session gauntlet (Ralph or independent judgement when requested), ending with `/sk:ship-full-detailed-workflow` on every PR it opened or pushed |
| `skills/sk/skills/monitor-daily-health-conversion-capacity-errors/` | `/sk:monitor-daily-health-conversion-capacity-errors` — daily read-only health check for any repo with connectors; builds the repo's `monitor` block on first run, then runs `bin/health-pulse.py`, triages and tunes |
| `skills/sk/skills/meta-dotagents-copilot-make-best-decision/` | `/sk:meta-dotagents-copilot-make-best-decision` — per alert, thread or ticket: research best practice, verify with read-only prod data, decide no action / Simon action / config / PR / re-architecture; PRs only where clearly right |
| `skills/sk/skills/work-investigate-and-fix/` | `/sk:work-investigate-and-fix` — front door for pasted production alerts and error reports; composes `/sk:work-full-detailed-workflow` as the build spine |
| `skills/sk/skills/work-verify-regressions-against-original/` | `/sk:work-verify-regressions-against-original` — records main's vanilla web and iPhone flows and the branch's on one local stack, classifies every logic, visual and payment difference, then walks the new flow end to end; a stage of both harnesses |
| `skills/sk/skills/work-ralph-loop/` | `/sk:work-ralph-loop` — direct or composed fresh-worker completion |
| `references/workflow-loops.md` + `bin/workflow-dashboard.*` | Default session gauntlet with continuous request reconciliation; Ralph and independent judgement are optional. `init` creates/reuses one task record, `add-section` appends one fully-shaped section, `link` prints the live URL when the gauntlet app is running (else the canonical offline HTML), and receipt-verified `stop` closes only its live viewer; Session record pools plan sources, decisions, history, artifacts and remaining work without a second store |
| `apps/gauntlet/` | Reusable Next.js live gauntlet viewer (Node 24 via nvm; `cd apps/gauntlet && npm install`), served on fixed port 4747. `bin/workflow-dashboard.py serve` starts or attaches to it, registers the plan over `/api/projects`, and prints the live `http://127.0.0.1:4747/p?plan=<abs>` URL; `export` still writes the offline single-file dashboard for sharing. Untracked runtime state: `~/.agents/state/gauntlet-projects.json` (registry) and `~/.agents/state/gauntlet-server.json` (server receipt) |
| `bin/presentation-shell.html` + `bin/presentation_build.py` | One offline frame composed by mockup, board and decision builders: compact controls sidebar, shell-only typography and System/Light/Dark theme, accessible reopen and viewing controls only. Captured content stays isolated; complete source data roundtrips through the builders’ CLI. |
| `bin/mockup-shell.html` + `bin/mockup-build.py` (+ `bin/mockup-shell.test.py`, `bin/mockup-synthetic-spec.json`) | Mockup adapter: Before/After, current-only two-pane comparison, exact device dimensions, state navigation, optional reversible highlights and separate History. Roundtrips preserve complete source data. |
| `bin/decision-artifact.py` + `bin/decision-artifact.html` | Compact proposal cards using the shared frame: one tradeoff, collapsed details and real previews. Proposals requesting feedback use one corner Generate & copy action; pure viewers stay read-only and CLI extraction retains metadata. |
| `skills/sk/` | My personal (`/sk:*`) skill plugin. Claude Code reads it here; `bootstrap.sh` symlinks it into `~/.agents/skills/` for Codex. **`skills/sk-work/` is NOT tracked** — see [§ Not tracked](#not-tracked-and-why) |
| `bin/node-runtime.zsh` | Node 24 selection for login, interactive and non-interactive zsh shells; tested with `python3 bin/node-runtime.test.py` |
| `dotfiles/zsh-work-codex.zsh` | The live `~/.zsh-work-codex.zsh` (symlinked here), subscription `CODEX_HOME` and `codex`/`claude` launcher functions |
| `dotfiles/gitignore_global` | The live `~/.gitignore_global` (symlinked here), git's `core.excludesFile` — personal/secret patterns plus `.context/`, so the agent scratch dir is ignored in every repo without touching any committed `.gitignore` |
| `hooks/config-branch-gate.py` (+ `bin/config_branches.py`, `bin/config_branches.test.py`) | UserPromptSubmit and PostToolUse Bash hook: claims a `config-update/*` branch for the session that drafts it and reports it to the owner on the next input while it is unlanded with no recorded blocker; a branch idle over 4 h is adoptable by the next session. Python standard library |
| `bin/config_land_queue.py` (+ `bin/config_land_queue.test.py`) | The one config landing marshal (merge-queue owner): `enqueue` hands a reviewed `config-update/*` branch off, detached Mac startup sources `bin/node-runtime.zsh` to select the same Node 24 and global tools as terminal shells; one marshal per machine derives live-symptom P1, standing-order P2 and maintenance P3 from required Evidence and changed files, shows rank/reason in status and lands by priority then enqueue FIFO via `bin/config-land-check.py`, records the landed sha and lag (`lag`, KPIS.md), runs one coalesced post-merge full suite for every pending landing when the queue empties (or every 5 landings), removes the merged worktree, and blocks a failed branch with its log; `waiting` feeds the SessionStart landing-lag warning. `wait --branch B` blocks until that attempt lands (exit 0) or is blocked (2), the one way to be told, run in the background. Python standard library |
| `hooks/config-status.sh` | SessionStart hook — loads the automatic audit/repair policy, moves tool-written settings keys out of the tracked `settings.json` and fast-forwards live main (`bin/settings_split.py`), reports any blocker left, out-of-sync config and pending branches for ownership-aware resumption |
| `bin/settings_split.py` (+ `bin/settings_split.test.py`) | Keeps the live checkout activatable: keys a tool wrote into the tracked `settings.json` (e.g. `autoMode`) move to the untracked per-machine `~/.config/agents/claude-settings.local.json`, which `bin/claude-launch.py` passes with `--settings`; then fast-forward and link repair; a fetch at most every 10 min per machine and one version line per session start; `remotes` fast-forwards every registered remote machine over ssh and imports the work connector catalog without credentials. `bin/config-land-check.py` runs `activate` and `remotes` after every landing `remotes` skips a machine ruled out in the registry; `stop-cleanup <machine>` stops that machine's own cleanup and runs before it is ruled out. |
| `hooks/memory-durability-guard.py` | PreToolUse (Edit/Write) — denies a memory file write whose fact `bin/learning_durability.py` classes SITUATIONAL (true now because of quota, load or today's priorities) or ONE-OFF, so a passing instruction never becomes a standing preference. Checks: `python3 hooks/memory-durability-guard.test.py` |
| `hooks/mainstream-first-guard.py` (+ `.test.py`) | PreToolUse (Edit/Write/MultiEdit, Bash) — denies creating a config-repo script under `bin/`, `hooks/` or `scripts/` until it carries a `mainstream:` line (option, adoption signal, link); notes an added dependency (manifest edit or install command), a new utility in any other repo, and a session's first heavy test or build run with no worker cap (`references/code-best-practices.md` § Mainstream first, `references/testing-strategy.md` § Resource preflight). Fails open |
| `hooks/worktree-path-guard.py` | PreToolUse (Edit/Write) — asks before a worktree session edits the main checkout or a sibling worktree by its absolute path, and denies an edit to a tracked file of the live `~/.agents` checkout, naming the `config-update/<slug>` worktree command, so parallel config sessions never share a working tree. Ignored areas (memory, `work/`, `.context`) stay open. Checks: `python3 hooks/worktree-path-guard.test.py` |
| `hooks/worktree-freshness.sh` | SessionStart hook — warns once when this worktree's branch is 10+ commits behind main, so stale-base work is caught before it starts rather than at merge. Detects and reports only |
| `hooks/orphan-worker-sweep.sh` | SessionStart hook — reports (never kills) orphaned framework dev-tool AND agent-spawned worker processes machine-wide (`chrome-devtools-mcp`, `wrangler`/`workerd`, headless `codex exec`), all with a PID 1 parent. Detection delegates to `bin/kill-orphan-workers.sh --list` |
| `bin/kill-orphan-workers.sh` | Clears eligible framework families (next/jest/vite, 20%+ CPU, 5min old, cwd in a git checkout, parent PID 1), captures descendants, re-scans and verifies. Agent candidates stay report-only. The session reaper handles receipt-bound completed agents through its separate lifecycle checks. `--dry-run` / `--list` / no-arg |
| `hooks/port-registry-sweep.sh` | SessionStart hook — reconciles the shared port registry and reports (never kills) local dev port holders and the shared heavy-work lease. Silent when nothing is held or booted and the workspace has no native project |
| `bin/host_platform.py` | The one host-platform probe: OS and native capabilities (`has ios-simulator`, `lockf`, `launchd`, `zsh-login`, `android-emulator`, ...). A missing one means "not available on this host": config-contract criteria in its `REQUIRES` print SKIP with the reason, and iOS work goes to a Mac host. `--audit-json` adds hardware and `--load-json` live load for the allocator. Offline test: `python3 bin/host_platform.test.py` |
| `bin/public_repo_scan.py` (+ `bin/public_repo_scan.test.py`) | Scans a PR on one of Simon's own personal tooling repos (`SCANNED_REPOS`: the Dark Night theme), which merge at their bar with no merge word: the repo's own tests on the head in a throwaway worktree, the secret and identity scan over its commits, plus home path, hostnames, registry machines and private IPs in the diff and in every changed image's bytes and metadata; records the passing head. Detail: `references/git-pr-deploy.md` § Stated merges |
| `bin/agent_roles.py` (+ `bin/agent_roles.test.py`) + `contracts/agent_roles.json` | The one agent-roles source: per role its Herdr space, skill, what it owns, the topics it routes down and where the rest goes up (Orchestrator owns all but the review belt; Reviewer only the belt; workers report to their parent, never to Simon). `route <role> <topic>` answers handle, up or down; `forward <role> --quote` relays Simon's words verbatim. Detail: `references/parallelization.md` § Agent roles |
| `bin/auditor.py` (+ `bin/auditor.test.py`) | One fresh, strong, read-only look at a plan before it starts and once at the end, called by the Orchestrator, the Reviewer, config work and the nightly run, and by itself in the background (`tick`): `ask` prints findings, `mark` and `miss` record how they turned out, `cases` replays what it once missed, `report` counts them. Approves nothing (`references/parallelization.md` § The plan check) |
| `bin/ask_audit.py` (+ `bin/ask_audit.test.py`) | What became of every ask Simon typed: lists the asks from his own messages, searches pull requests, commits, rows, workers and replies for proof, and calls an ask done only on proof. `run` is read-only, `--file` gives each open ask a row with an owner, `tick` runs it once per interval, `report` says when nobody checked (`references/parallelization.md` § The check on open asks) |
| `bin/ask_score.py` (+ `bin/ask_score.test.py`) | How often the check on open asks is right: `mark` and `miss` record how a verdict turned out and save each wrong one as a private case, `cases` runs them all on a new version, `score` prints right, wrong and missed per day. `bin/config-land-check.py` refuses a changed `bin/ask_audit.py` without a passing run (`references/parallelization.md` § The check on open asks) |
| `bin/agent_door.py` (+ `bin/agent_door.test.py`) | Counts every observed agent send by native role and the one `messages.kinds` catalog; refuses nothing and records no message text. `report --json` exports aggregates, `report --fleet --counts-only` requests only safe aggregates, and missing sources remain unobserved. Orders still bind only the native parent (`references/parallelization.md` § Agent roles) |
| `bin/quiet_reports.py` (+ `bin/quiet_reports.test.py`) | Count-only quiet-report audit using the shared kind catalog; appends proposed decisions/timing metadata to the existing message log and replays local native observations into metadata-only files and aggregate numbers. The policy switch stays OFF |
| `bin/routing_check.py` (+ `bin/routing_check.test.py`) | Next-input routing context reports a config edit that missed `/sk:agent-config-update`; the intake line routes every task as `/sk:meta-dotagents-copilot-start-here-for-any-task` does |
| `bin/human_record.py` (+ `bin/human_record.test.py`) | The one shared record of Simon's typed exit words, merge orders and draft entries (state/human-record.jsonl, relay-key signed, re-verified against his typed transcript), so an exit typed in any session, Claude or Codex, on any machine, releases draft mode in every session (`references/workflow-loops.md` § Draft mode). Standing-policy verification checks the original native human event for the same project, session and timestamp. |
| `bin/draft_mode.py` (+ `bin/draft_mode.test.py`) | Draft mode's trigger: `hooks/task-intake.sh` injects a `DRAFT MODE` line for Simon's design or visual feedback on open work (a PR, preview, screenshot) and draft bounds for a worker brief that starts `Mode: draft` (`references/workflow-loops.md` § Draft mode) |
| `bin/skill_event.py` | The one definition of a skill run on either host (Claude's Skill tool, or Codex's read of the skill's SKILL.md), read by `bin/agent_runtime.py`, `bin/routing_check.py` and `bin/skill_match.py` so stage receipts and routing checks count Codex runs |
| `bin/skill_match.py` (+ `bin/skill_match.test.py`) | Skill routing made mechanical: `hooks/task-intake.sh` injects the skills a prompt or worker brief requires (named, description trigger, known-skipped shapes such as a connector read or a PR's screenshots); next-input context reports a finding when one was neither run, briefed nor declined, or a human login/dashboard ask lacks session resolver output or completed route outcomes, independently of skill matching; `bin/kpi.py` reports the miss rate (KPIS.md) |
| `bin/obligations.py` (+ `bin/obligations.test.py`) | Delegated and deferred asks resurface by themselves: `due` lists open reconcile clauses whose `when:` trigger fired (landed, ready, merged events), that name no `owner:`, or that are overdue, plus delegated `done` lines without evidence; the intent-ledger hooks show them as next-input context; `stats` feeds KPIS.md Ask coverage; `open` is the one view of every open obligation (ledger threads, merge orders, scheduled runs, worker hand-offs) and its `hook` turns READY messages into items, injects OVERDUE lines and reports unregistered promises and unrelayed READY or BLOCKED worker reports; `index` is the ledger of ledgers and `asks` lists every typed ask with its verdict (askClosedRatio in KPIS.md). `needs-you` supplies verified actions for orchestration status and the ready-only reply footer when the list changes. `handback` ties the human action to a source ask or comment and records the link, PR head, changes and inspection target, or decision options, reply words and recommendation. PostToolUse delivers completed advisories and refreshes the view asynchronously. Footer delivery never blocks Stop. Explicit full progress requests use `status` for every pending task by priority with a progress bar. See `references/tldr-report-formats.md` § Needs you and `references/planning-and-tracking.md` §§ Delegated and deferred asks, Open obligations |
| `bin/ask_watch.py` (+ `bin/ask_watch.test.py`) | Run by `work_queue.py check --apply` at every orchestrator wake: each open Simon ask (merge order, typed request, scheduled check) with no live owner and no progress past its interval (merge order 30 min, other asks 60 min) is relaunched or re-queued and printed first as `ORDER NOT MOVING #N` / `ASK NOT MOVING:`; an ask closes only on delivered evidence. Detail: `references/planning-and-tracking.md` § Open obligations |
| `bin/lost_machine.py` | Restarts the high-priority PRs of a machine silent for 5 minutes from their pushed heads, on another machine; when it answers again, cancels an unstarted restart or tells the old worker to stop. Runs inside `bin/work_queue.py` passes |
| `bin/work_queue.py` (+ `bin/work_queue.test.py`) | Keeps every machine fed from the one work queue (`machine_allocator.py`'s parked store): `next` places priority/oldest queued work using fresh fleet load, including owner follow-ups; Mac-only items stay on the Mac, `report` records a worker's done, ready or blocked (a wait names the step only Simon can do), `check --apply` finds and fixes slots idle 10+ minutes beside a fitting item; its bounded UserPromptSubmit `hook` turns worker reports into explicit QUEUE NEXT dispatch commands. `launch --claim` rechecks the row constraints and auto-binds its worker; uncertain native starts retain their claim. Detail: `references/parallelization.md` § Keep every machine fed from one queue |
| `bin/machine_allocator.py` | Queues new work at macOS memory-pressure critical (warning only beside another memory line), active swap paging, or available RAM below its shared floor; `local-capacity.py` uses the same memory admission inputs. Holds each machine at its agent cap by cores and RAM, launched agents included; the weakest machine fills last with small jobs only. Places each task on a machine: local registry (`machineRegistry` in identity.local.json, outside the repo), capability audit, live load over ssh, hard filters for platform, work/personal boundary and subscription, then CPU-capacity-weighted least-loaded scoring (published Geekbench 6 per-core scores x physical cores; clock fallback and opt-in suspect-remote probe; all priorities favor capable servers before Mac spill, ranking CPU capacity by free RAM, measured utilization and load per vCPU; new work queues above 1.5 load per vCPU on Linux, and on macOS only while CPU idle also confirms saturation, because macOS load counts disk wait; normal and low admissions are paced toward a target CPU band by `admission_pacing.py`); `recommend` picks whole vs split from clean timed runs. `park` records a paused or queued heavy task and `fill` (run at every orchestrator turn boundary) names the one to resume per machine once it stays free with a reserve slot; `park --brief --owner --where mac|any` makes the same store the one work queue `bin/work_queue.py` serves. One priority model (`live > high > normal > low`): `route`/`ack`/`live-check` send a live item to an agent that can read it now and re-route it to the orchestrator after 2 minutes without an ack; `ab-plan`/`ab-verdict` run timing comparisons interleaved. Detail: `references/parallelization.md` § Place tasks across machines. Offline test: `python3 bin/machine_allocator.test.py` Each machine carries one role, `orchestrator` (exactly one) or `worker`: `show`, `role`, `set-role` (`references/parallelization.md` § Machine roles). Full-budget VPS profiles use observed CPU history and a local credit estimate, with sustained-steal and memory backoff. `rebalance --event wake` records current fleet load; costed running decisions join acceptance and completion by ID, with a measured last-five kill switch. |
| `bin/phone_preview.py` (+ `bin/phone_preview.test.py`) | Existing Next dev + API phone preview in one orchestrator call, target under two minutes. Chooses claimed private Serve ports, restarts only owned Next, verifies both endpoints and records scoped teardown/restoration. Uses installed Tailscale, curl, lsof and Node; no new credential. |
| `bin/port-registry.sh` | Machine-wide port coordination between sessions that can't see each other: `claim` / `release` / `check` / `list [--tsv]` / `wait` / `reconcile` / `reap`. Exit 3 = held by another live session, 4 = a listener nobody claimed, 5 = a lane whose workspace is gone but whose server still listens. A lane survives with no listener while a live Claude session works in that workspace; a lane whose workspace is confirmed deleted and has no listener is dropped at once. Offline check: `bash bin/port-registry.test.sh`. Writes `~/.agents/port-registry.md` (untracked). Protocol in `references/dev-server-hygiene.md` |
| `bin/test-browser.sh` | Resolves the newest Playwright-cached Chrome for Testing at run time and launches it with remote debugging (`--port`, `--profile`, `--size`, `--pos`), reusing one already on the port and refusing a port held by another browser; `stop` shuts down the one on a port (and profile) and waits for the port to free. The test browser every browser operation uses (`references/browser-debugging.md` § The test browser); the chrome-devtools MCP attaches to its port |
| `bin/test-browser-tabs.py` | `label` prints the tab-label keeper script (`evaluate_script` after `new_page`, `initScript` on every `navigate_page`); `list` / `sweep` class the test browser's pages and close the stale ones (blank, unlabelled, ended or idle owner, own earlier task). Heartbeats in `~/.agents/test-browser-walks/` (untracked) (`references/browser-debugging.md` § Tab labels and stale tabs) |
| `bin/port-slot.sh` | Gives a worktree its own LANE of dev ports (slot 0-9, `base + N*10`) so several sessions run stacks at once. Claims lazily, sweeps eagerly, kills only a server whose worktree was deleted, records each run to `logs/isolate-runs.jsonl` (self-trimming). Base ports discovered, never hardcoded. Driven by `/sk:work-isolate-environment` |
| `bin/local-capacity.py` + `bin/native-slot.sh` | Three cooperative heavy-work leases (`HEAVY_SLOTS`), one per owner, across local projects; one simulator machine-wide (`MAX_BOOTED_SIMULATORS`); an owner's next `claim-sim`/`stack-acquire` (or `native-slot.sh handoff` before an Android emulator) shuts down its previous simulator or stack; at most two Docker dev stacks (`stack-acquire`, derived from the Docker VM size) with event-driven idle-stack teardown. Ordinary admission defers only on low CPU idle or high confirmed load; memory pressure is never a factor (`cpu` prints the reading). Session priority permits one supervised command, a simulator run included, for its own `--max-min` under CPU contention, within the slot cap; expiry or replacement ends that allowance. `status` and `watchdog` flag hot processes, unleased simulators and extra test browsers; `reclaim-sim` shuts down and unclaims an unleased simulator only when its claim owner has no live session, and the refusals and watchdog lines print it only then. The Python engine admits foreground work, bounds native stages, tracks simulator claims and attempts bounded shutdown of only the owned device before release. Uncertain owners remain for inspection. A `capacity warning:` line (never a refusal) flags an `--owner` that names another checkout's priority grant or simulator claim. The shell file preserves `run` / `list` / `claim-sim` / `release-sim` / `reclaim-sim` / `jobs` for existing callers, using the same engine and exit 75 when admission defers. Runtime state stays under `~/.agents/state/local-capacity/`. Offline checks: `python3 bin/local-capacity.test.py` and `bash bin/native-slot.test.sh` |
| `bin/skill-context.py` | Read-only git facts a skill asks its worker to run from the PR checkout: `origin`, `diff-scope`. sk skills carry no dynamic-context (`!`) line, because Claude Code refuses any in a worktree-isolated agent and runs them in the session cwd; the contract suite holds that |
| `bin/session-root.sh` | One session, one root: keys each session's record by session id, anchored to the git root it started in (`CLAUDE_PROJECT_DIR`), so `hooks/task-intake.sh`, `hooks/intent-ledger.sh`  and `bin/workflow-dashboard.py` init/link keep ONE plan and ONE ledger wherever the shell moves. State in `~/.agents/.session-root/`. Checks: `bash bin/session-root.test.sh` |
| `bin/data_broker.py` (+ `bin/data_broker.test.py`) | Remote data requests: `gate` verdicts each read in a remote session's `DATA REQUEST:` block (writes, credential asks and unknown capabilities refused, the prod quiet window deferred), `register` records inactive definitions; `start`/`serve` run one task-bound event subscription with fixed SQL/Logs templates, typed checkpoint bindings and automatic quiet-window deferral; `reply` projects/redacts results directly to the worker, signed measurement receipts stay home, `count` prints the hand-back line |
| `bin/rollout_sources.py` (+ `bin/rollout_sources.test.py`) | Fixed GitHub mutation-step and public provider history readers for the task broker; emit aggregate counters and explicit coverage gaps, preserve failed-read veto receipts and keep unproven history manual |
| `bin/guarded_rollback.py` (+ `bin/guarded_rollback.test.py`) | Home-side guarded rollback from signed observations and native merge/deploy proof; switch-off first, then an exact revert through CI and the pinned landing gate. Uses the existing registry and subscription worker launcher; no new keys or daemon |
| `bin/orchestrator_log.py` (+ `bin/orchestrator_log.test.py`) | The orchestrator's placement evidence: `snapshot` records each agent terminal's status per Herdr space and machine, `wait` a placement or lease wait, `summary` the idle and wait figures per machine and `lb_metrics` the load-balancing SLIs (live wait, idle capacity while work was parked, overload minutes) for the end-of-session learning; untracked `state/orchestrator-log.jsonl` |
| `bin/finish_line_ledger.py` (+ `bin/finish_line_ledger.test.py`) | The finish-line verdict ledger: `record` appends a MERGE/CLOSE/FLAG to the untracked `state/finish-line-verdicts.jsonl`, `outcomes` reads each PR's later state and marks WRONG verdicts for the end-of-session learning |
| `bin/learning_durability.py` (+ `bin/learning_durability.test.py`) | The durability gate for every learning before it becomes config or memory: an independent Haiku judge (`bin/haiku_judge.py` kind `learning-durability`) classes each candidate PERMANENT, SITUATIONAL or ONE-OFF, with a cue scan as fallback; only PERMANENT lands, and a SITUATIONAL one yields its general mechanism to classify instead. CLI: `classify "<learning>" ...` |
| `bin/decision_ledger.py` (+ `bin/decision_ledger.test.py`) | On prompt intake, records finite PR tasks and persistent policies in `<project>/.context/decisions.jsonl`. The dashboard generates Standing orders separately from Tasks and retains unverified entries after source cleanup. A verified class directive can narrow the registered `monitoringOnly` scope. Matching PRs require its full validation bar and gate PASS at the exact head. The class can waive screenshot and comparison-video evidence only. CLI: `list`, `quote <id>`, `cancel <task id>`. `supersede --to <PR>` or `--to-main` closes inputs with no unique change, links the destination and records revision evidence. It retains branches and preserves the scope of existing orders and holds. |
| `bin/repo_freshness.py` | SessionStart + UserPromptSubmit hook (`hook`) — fast-forwards each main checkout agents use (session repo, recent `~/dev` repos, the repos behind `~/.herdr/worktrees`) to its remote default branch when clean and on it; otherwise one line says N behind and why. Background fetch, 60 s timeout, hook under 2 s. CLI: `sync`, `status`. Checks: `python3 bin/repo_freshness.test.py` |
| `bin/scheduled_tasks.py` | PostToolUse (CronCreate, CronDelete, CronList) + SessionStart + UserPromptSubmit hook (`hook`) — durable copy of every scheduled task in `<project>/.context/scheduled-tasks.json`, so a timed resume survives a session restart; a missed one is surfaced once as OVERDUE (run first), an unarmed one as PENDING (re-arm). No daemon. CLI: `list`, `due`, `done <id>`, `cancel <id>`. Checks: `python3 bin/scheduled_tasks.test.py`. Each task stays in its creating session. Heartbeat checks for a 30-minute recurring session wake while agent-owned items remain and request its deletion when they finish. |
| `bin/merged_branches.py` (+ `bin/merged_branches.test.py`) | Merged-branch sweep, run in each project repo at session end: deletes the GitHub user's own branches whose PR is merged or closed, on origin and locally, each behind a containment proof; tags a closed PR's unique remote tip `archive/<branch>` first; keeps open-PR, worktree and post-merge branches. `sweep` is a dry run, `sweep --apply` acts, `check-push <branch>` refuses a push to a merged PR's head. Checks: `python3 bin/merged_branches.test.py` |
| `bin/refresh_merges.py` (+ `bin/refresh_merges.test.py`) | Refresh-merge counter for PR branches: `check <source>` before merging main or a parent branch refuses a third clean (conflict-free) merge in a day while CI is green; `audit --day <date> <branch>...` fails a branch over the limit. Checks: `python3 bin/refresh_merges.test.py` |
| `bin/session_park.py` | Parks done or idle agent sessions (local `hc` terminals idle at least `park_idle_min`, never the Orchestrator, Reviewer, this session or one holding a capacity lease, simulator or stack) under memory pressure, oldest idle first, records each resume command in `~/.agents/state/parked-sessions.jsonl`, measures memory after, and keeps or tunes the policy (`candidates`, `auto`, `list`, `resume`). Run by a `local-capacity.py` memory deferral; no daemon. Checks: `python3 bin/session_park.test.py` |
| `hooks/prompt-intake.sh`, `bin/prompt_hook.py`, `bin/intent_intake.py`, `contracts/prompt_hooks.json` | Single bounded UserPromptSubmit entry. The catalog separates durable intake from deferred work. Run `python3 bin/prompt_hook.test.py` to exercise the deadline, context delivery and transcript locks. |
| `bin/transcript_index.py` | Incremental transcript reader (log-shipper offsets, event-sourcing folds): each hook reads only the bytes a session appended since its last read, from `<session>/index/` beside the transcript, or from the file's end. Keeps a multi-day orchestrator's merge check under 5 s. `stat <transcript>` / `rebuild <transcript>`. Checks: `python3 bin/transcript_index.test.py` |
| `bin/state_retention.py` | Bounds state growth (logrotate/journald-style windows and caps, Kafka-style compaction): moves closed intent-ledger entries, closed decisions and done plan sections to a gzip archive in `~/.agents/state/ledger-archive/`, deletes idle generated caches under `.context` and idle session scratch, rotates config logs over 4 MB. Run by every reaper sweep; `measure --root <repo>` and `compact --root <repo> [--machine] [--dry-run]`. Checks: `python3 bin/state_retention.test.py` |
| `bin/ended_sessions.py` (+ `bin/ended_sessions.test.py`) | What ended agent sessions leave in the temp folders: programs (idle 12 h, a preview 48 h), scratch folders and repo clones, unsaved work moved to `~/.cache/agents-kept`. Run by every reaper tick, and at once while memory, swap or a memory-backed `/tmp` is over 80%. `sweep --dry-run` lists it |
| `bin/session-reaper.py` | SessionStart + SessionEnd hook (`hook`) — starts one detached, one-shot run; also on a PR merge/close (`kick`, from `bin/decision_ledger.py` and `bin/obligations.py`), and with no event (`tick`) from the nightly LaunchAgent on macOS and an hourly systemd user timer on Linux (`install-timer`, run by `dotfiles/cloud-setup.sh`). Ends finished worker terminals (`hc kill`) with process-bound Claude/Codex transcripts and no open work or leases; clean merged worktrees may remain, breaking the process-cwd deletion cycle. Open PR resume points stay; explicitly completed helpers or superseded sources with a live replacement may close, and closes Herdr spaces whose folder is gone. Removes only gated leftovers of ended sessions, learn-first: merged, clean, idle ordinary worktrees and their merged refs (never `--force`, never a remote), merged `worktree-agent-*` refs, empty `session-env` dirs, per-session config state, simulators a session created (not `agent`, not `<purpose> for <name>`), and idle rebuildable Docker data (its `docker_sweep` is the one Docker cleanup policy). `sweep --repo <root> --dry-run` prints every verdict; log in `~/.agents/state/session-reaper/`. Checks: `python3 bin/session-reaper.test.py`, `python3 bin/session-reaper-workers.test.py` |
| `bin/session_learning.py` | One record per session that the end-of-session learning covers it (`~/.agents/state/session-learning/<sid>.json`), copied from the ledger's learning note by `hooks/intent-ledger.sh`. Every cleanup path gates on `covered`; `pending` lists ended sessions still unlearned; `prune-state` owns `.intent-ledger` / `.session-root` / `.session-intake` pruning (age AND learned) |
| `bin/nightly_landing.py` (+ `bin/nightly_landing.test.py`) | The check before a config landing: reads from the process tree how the run was started; a nightly one is refused when it touches a sealed file, changes a hook without a recorded failure and a test, or makes a guard refuse less on main's tests or on replayed real refusals. Refused branches are listed in `proposals.md` for the morning. |
| `bin/nightly_learning.py` (+ `bin/nightly_learning.test.py`) | The nightly config learning: a launchd LaunchAgent (`com.agents.nightly-learning`, 03:30 local, plus at wake/login after a miss) learns from every transcript and log newer than the bookmark `~/.agents/state/learning-bookmark.json`, capped per run, advancing only on success; lands only durable config fixes; morning summary under `~/.agents/state/nightly-learning/`, shown once by `hooks/config-status.sh`. Also starts a read-only fleet health pass before launchd learning. CLI: `status`, `run --dry-run`, `install`, `uninstall`, `schedule-catch-up` |
| `.githooks/pre-commit` + `dotfiles/secret-scan.sh` | Secret gate (gitleaks + grep fallback) — blocks any commit staging a secret |
| `.githooks/commit-msg` | Conventional-commit gate — rejects a non-conforming subject line. The written standard lives in `references/git-pr-deploy.md`; this makes it bite in this repo |
| `dotfiles/sync-config.sh` | On-demand commit + push of config changes (used by `/sk:agent-config-sync`) |
| `dotfiles/cloud-setup.sh` (+ `dotfiles/cloud-setup.test.sh`) | Cloud counterpart to `bootstrap.sh` — clones this repo to `~/.agents` on a fresh cloud box (Claude Code on the web, a container) and runs `bin/agents-link.sh install` to link what Claude Code reads into `~/.claude`. Paste its contents into the environment's setup-script field; comment out the agents-link line for a Codex-only box |
| `dotfiles/Brewfile` | Reproducible CLI deps (codex, gitleaks, jq, ffmpeg, pillow, uv, ripgrep) — `brew bundle` |
| `dotfiles/apt-packages.txt` | The Brewfile's Linux counterpart for a remote box (ruby, python3-pil, ffmpeg, zsh, bubblewrap, libatomic1), so the contract suite and the lander pass there; `dotfiles/cloud-setup.sh` installs it with passwordless sudo |
| `dotfiles/agents-docker-firewall.sh` | Host layer that keeps Docker-published ports off a Linux box's public and LAN interfaces through Docker's DOCKER-USER chain; the hourly reaper tick runs its `ensure` with `sudo -n`, no unit (`references/remote-machine-setup.md` § Host platform, § 7 row 7d) |
| `dotfiles/remote-box-userspace.sh`, `dotfiles/remote-box-sudo.sh`, `dotfiles/remote-box-login.sh` | User-space tooling, initial tailnet enrollment, one-time root prerequisites and subscription logins; startup-risk detection selects affected-only reboot delegation and proof (`references/remote-machine-setup.md` § Startup detection / Run order) |
| `dotfiles/herdr-startup.sh`, `dotfiles/agents-herdr-start.service` | Linux user startup trigger invokes native `hc server start` once; existing linger starts the user manager, and Herdr retains service/process/update ownership |
| `skills/sk/skills/agent-config-sync/` | The `/sk:agent-config-sync` skill — safe commit + push of this repo |
| `skills/sk/skills/setup-connectors/` | The `/sk:setup-connectors` skill — guided connector setup + doctor + migration audit (no arg does all three) |
| `skills/sk/skills/setup-remote-machine-copilot/` | The `/sk:setup-remote-machine-copilot` skill — guided setup and check of a remote Linux agent box; does what it can over SSH, one block of human-only steps, verify pass table |
| `skills/sk/skills/agent-config-self-development-research/` | The `/sk:agent-config-self-development-research` skill — quarterly research pass over the config, the skills, the packs and the CLI deps against primary sources; proposes, never applies |
| `bin/superspeed-dispatch.sh` | Engine for `/sk:work-superspeed`: launches provider-matched workers with exclusive file ownership, checks each effective Claude child's verification against user/project/local permissions before launch, verifies artifacts on disk, and records timing and status. Static preflight refuses unsupported commands; it never grants permissions. |
| `bin/superspeed-dispatch.test.sh` | Regression test for the dispatcher, with `claude` stubbed so it spends nothing. Asserts the one failure no other signal catches: that the run EXITS once its slices do. A bare `wait` also waits on the concurrency sampler it kills afterwards, which deadlocks a run whose slices all succeeded. Also asserts the sampler stops, the per-slice completion lines and parallel summary are printed, and each slice writes its own status so a killed run still holds the truth |
| `bin/screenshot-report.py` (+ `bin/screenshot-report.test.py`) | Offline screenshot report renderer for `/sk:ship-screenshot-changes`; schema and procedure in `references/screenshot-review.md`. Uses Python standard library; no new dependency or credential |
| `bin/pr-evidence.py` (+ `bin/pr-evidence.test.py`) | The shared PR evidence composer. `compare` makes ONE step-aligned left-base/right-head MP4 with title, scenario/tag/sha bars, chapters and a written verdict/timestamp table. `shots` makes static before/after pairs with outline callouts. Text stays above the UI. `run` and `video` remain local diagnostics. All video commands draw logged taps or require a no-taps reason. `size-images` sizes uploaded PR images and escapes alt text. `one-set` keeps ONE current evidence set in a PR body and minimizes superseded evidence comments. Method in `references/screenshot-review.md`; uses existing Pillow + ffmpeg (Brewfile). |
| `bin/design-diff.py` (+ `bin/design-diff.test.py`) | Any-engine pixel diff of a design image against a built capture: changed %, the largest changed regions in CSS px, `--mask` for recorded exceptions, and a design \| built \| changed PNG panel. Method in `references/workflow-loops.md` § Build from a supplied design source. Python standard library; PNG input |
| `bin/design-type-match.py` (+ `bin/design-type-match.test.py`) | Names a flat design image's font weight and family: the median stroke of a text box against each candidate font file rendered at the measured size and scale, with ink-width deltas and the closest file. Method in `references/workflow-loops.md` § Build from a supplied design source. Needs Pillow |
| `bin/kpi_verdict.py` (+ `bin/kpi_verdict.test.py`) | Statistics, rule table, double check and verdict ledger (`state/verdicts.jsonl`) for the corroborated-verdict skill; `due`/`score` feed the end-of-session learning. Stdlib only. `replies` counts, once a night, which business picks sent to Simon showed LTV:CAC and revenue per user |
| `bin/machine_health.py` (+ `bin/machine_health.test.py`) | Two-hour checks at the existing orchestrator heartbeat, plus a forced check from the existing nightly job. Reuses the native status collector, records one incident obligation and optionally delegates cleanup to the existing reaper. No new LaunchAgent. |
| `skills/sk/skills/monitor-machines-health-periodic/` | `/sk:monitor-machines-health-periodic`: inspect logs and pressure on every machine, triage incidents and repair recurring config defects through the existing update/sync flow. |
| `bin/admission_pacing.py` (+ `bin/admission_pacing.test.py`) | Paces normal and low admissions per machine toward a target CPU band (`target_util_low`..`target_util_high`, tunable allocator thresholds): damped CPU signal, AIMD step per window, one per window in band, one per three windows above it, overload hysteresis to `backlog_release_load_per_core`. Used by `machine_allocator.py` on every live read. |
| `bin/usage_history.py` (+ `bin/usage_history.test.py`) | `summary`: per machine per UTC day p50/p90/p99 CPU, RAM and load, idle/band/saturated/starved shares, CPU histogram, admitted/queued counts and queue wait, from `state/machine-health/samples.jsonl` and `state/orchestrator-log.jsonl`. `tune` (run nightly by `nightly_learning.py`) moves the admission band one bounded step with its evidence. |
| `bin/machine_status.py` (+ `bin/machine_status.test.py`) | Read-only status for the Mac and every Herdr machine, native CPU/RAM/swap/disk and process ownership metadata, sanitized OOM/error summaries, existing sysstat history and 24-hour terminal sparklines. Local records are private under `state/machine-health/`. Headline/allocator agent counts use native Herdr sessions, retaining raw executable-name counts as lower bounds. No new package or service. Linux headline/admission CPU shares a sysstat ten-minute or settled five-second window, with labelled instant and vCPU load context. |
| `bin/deps_update.py` (+ `bin/deps_update.test.py`) | Nightly currency for what the config builds on: `brew outdated` over `dotfiles/Brewfile` (formulae and the Codex cask), the third-party skill packs and `# deps: github` release pins. Upgrades non-breaking releases and reruns the config tests naming each tool; a major or breaking release stays pinned as one `DEPS DECISION` (`upgrade`/`keep <name>`). Called by `bin/nightly_learning.py`; state in `state/deps-update/`. Homebrew + gh. |
| `bin/herdr_update.py` (+ `bin/herdr_update.test.py`) | Daily stable Herdr updates through verified staging and the native vendor swap, from the existing nightly job and Linux cleanup timer. Live or unknown local workers defer changes; failed/deferred checks retry next tick. Shared admission with `bin/worker_launch.py` excludes managed starts during a swap. Private results in `state/herdr-update/`; machine status/health surface failures and checks older than 3 days. See `references/remote-machine-setup.md` § Automatic Herdr updates. Python standard library and the existing curl/tar. |
| `skills/sk/skills/monitor-machine-status/` | `/sk:monitor-machine-status`: on-demand fleet status table for Simon and agents; see `references/machine-monitoring.md`. |
| `bin/health-pulse.py` (+ `bin/health-pulse.test.py`) | Daily production health pulse: runs every read-only probe a project's `monitor` block enables (Supabase capacity, logs and advisors, project SQL metrics, RevenueCat, Stripe CLI, Twilio, cross-source corroboration) and prints a digest ranked worst first; `--draft` derives a first-run block from the connectors. Snapshots go to the untracked `monitor/`. Python standard library; `references/production-monitoring.md` holds the method |
| `bin/ci-gate-list.py` (+ `bin/ci-gate-list.test.py`) | Local CI gate list: prints every `run:` step of every GitHub Actions job triggered by `pull_request` or `merge_group`, with working directories, `if:` conditions and `CI-only?` marks for steps needing services or containers, then a `TOTAL` run-step count; `references/testing-strategy.md` points here. Python standard library plus the system `ruby` for YAML |
| `bin/agent_sends.py` (+ `bin/agent_sends.test.py`) | Tells an agent's message that lost its sender label from Simon's own typing: a digest of every agent send, its own scheduled wake-ups, and text naming a PR with a result. Refused text orders no merge and is shown at once. Not proof against faking |
| `bin/worker_liveness.py` (+ `bin/worker_liveness.test.py`) | `check` reads each Agent-tool worker's transcript and checkout and prints DONE (handed back), RUNNING or STALLED (no hand-back, no entry for 20 min), with its last words, checkout and uncommitted count; the prompt hook reports each newly stalled worker; the obligations gate and heartbeat share screen observations. Queued messages at an idle prompt or no progress past twice the ETA means WEDGED. `send <terminal> <text>` confirms an accepted native send when its turn advances; healthy busy work stays pending without duplicate sends. Idle delivery retries once, then names a visible recovery command. `report --timezone <IANA zone> --text <report> --url <asset URL> --expect <build marker>` verifies a Simon-blocking wait against the artifact; `--asset <path>` checks a local artifact. It flags bare clocks, foreign zones, stale waits and remaining ETAs over 10 min. Bash hooks observe standalone raw `hc send` receipts and flag bare clocks. `bin/observed_progress.test.py` replays the incidents. `references/parallelization.md` § Verify a worker is alive before you call it running. Python standard library |
| `bin/config_health.py` (+ `bin/config_health.test.py`) | Finds config parts broken right now (KPIS.md: config parts broken past 24 h = 0): hook and stdio MCP commands that cannot start (missing file, broken venv symlink, missing shebang interpreter, a Python hook that does not compile), parts the event log records failing (`hook_error`, `mcp_failed` from `bin/config_events.py`), a stalled extractor, failed `com.agents.*` launchd jobs, a current Claude model with no saved effort level, and parts that run but miss their outcome (hooks killed at their limit, failed queue reads, stuck queue rows, a status command that crashes, an observation with no reading). `own` and `open` keep each finding as a repair item with an owner. `session-line` prints a `CONFIG BROKEN` block at SessionStart through `hooks/config-status.sh`; every nightly run starts with a `scan` and repairs `config` parts from its untracked findings file. Read-only; never prints a command's arguments. Python standard library |
| `bin/supervisor.py` (+ `bin/supervisor.test.py`) | The supervisor: one reconcile pass (Kubernetes control loop, systemd watchdog stop, Erlang restart intensity, Celery/Sidekiq requeue and dead set) on each turn (`hook` on UserPromptSubmit, debounced 5 min per session) and every `bin/session-reaper.py tick` (nightly on macOS, hourly systemd timer on Linux). It detects and proposes; it never signals a process or ends a terminal itself. For the pass's OWN session only it proposes: stopping a stale background task's process group (no output 30 min, no live wait beacon), stopping a duplicate config lander (its branch is in the marshal queue) or a suite-lock holder with under 2 CPU s in 15 min while others wait, and re-queueing a stalled worker of its own terminal with an open PR (3 per 6 h, then the dead set). The next prompt lists each proposal with `supervisor.py apply <id>`, which the session's agent runs as a normal visible command that the permission system reviews; `apply` re-checks the ownership proof (pgid, receipt) first. Another live session's item is logged `due`; an ended session's orphan is reported only. To let stops run with no per-kill review, Simon adds a permission rule for `supervisor.py apply` in his own settings; no agent wires that. Logs `~/.agents/state/supervisor/actions.jsonl`; `summary` (under `obligations.py status`), `kpi` (KPIS.md: stale items older than 1 h = 0), `session-line` (SessionStart). Python standard library |
| `bin/wait_beacon.py` (+ `bin/wait_beacon.test.py`) | Wait beacons: a long wait writes `<pid>.json` (what, reason, heartbeat) under `$HERDR_WAITS_DIR` or `~/.local/state/herdr/waits`, refreshed each re-check and removed at its end, so Herdr's Agents list shows "queued: <reason>" instead of "stale". `local-capacity.py background-wait` publishes one while a config suite is held; `wait_beacon.py run --what "<label>" -- <cmd>` wraps any other background wait. Python standard library |
| `bin/pr-ci-wait.py` (+ `bin/pr-ci-wait.test.py`) | The one PR CI wait after a push: `--repo owner/name --pr N [--sha S] [--require JOB] [--once]` (`S` full or 7+ hex abbreviated) exits 3 on a conflicting PR, 4 when no run starts for the head sha in 10 minutes, 7 at once when the head defines no workflow and reports no check (no CI), 1 on a failed check, 5 when the head moved, 6 on its own timeout, and 0 only when every check for the head is terminal and green; `--once` reads one time (6 = still pending), the CI leg of `intent-ledger.sh gate PASS`; retries transient gh 5xx errors. `references/git-pr-deploy.md` § After a push points here. Python standard library; needs `gh` |
| `bin/pr-landing-gate.py` (+ `bin/pr-landing-gate.test.py`) | Landing-gate checker for a fetched PR: `--repo owner/name --pr N` reads the body, `body_html` and review threads through `gh`, prints one FAIL line per missing row (TLDR + Do line, Deploy TLDR, journeys, test matrix counts, prod data, deploy safety, screenshots, collapsed `<details>`, images that did not render in `body_html`, unresolved threads). Owns the PR body's section headings and the Light-tier body (fewer rows; native rows only when the diff reaches an installed build, minus the overlay's `installedBuilds.pathsIgnore`). `--feedback-count` lets `hooks/intent-ledger.sh` drop a Light PR's feedback stage when it has none. `hooks/intent-ledger.sh gate PASS` runs it for a branch with an open PR. Python standard library; needs `gh` |
| `bin/visual-check.py` (+ `bin/visual-check.test.py`) | Hand-off check for any visual artifact: opens the exact file or URL headless (Node Playwright), screenshots every `--state` x `--viewport`, fails on a blank page or region, a region cut by an ancestor, missing text, page error or failed request, prints the pass table; `--wait-for CSS` waits for data rendered after load, `--route GLOB=FILE` serves a local page an API fixture. Method in `references/screenshot-review.md` § Hand-off check. A page too large for one screenshot fails with its size and `--split-hint`. Python standard library; Node Playwright found by `bin/node_playwright.py` |
| `bin/node_playwright.py` | Shared Node Playwright lookup (env, the current repo and its other worktrees, the global npm root, `~/.agents`; a miss lists every place searched and the global install command) and the measured one-screenshot area limit, used by `visual-check`, `mockup-shots` and `design-board`. Installs nothing; the global install is § Agent setup step 4 |
| `bin/design-board.py` + `bin/design-board.html` (+ `bin/design-board.test.py`) | The board adapter composes the shared presentation frame: phone frames in titled sections on a pan/zoom canvas, picks badged, hidden frames kept in the spec, `window.__measure()` and `window.__flatten()` hooks for the capture loop, every image and the font stored once in the `#spec` island and filled into the frames at runtime; `build`, `extract`, `example`, `check` (runs `bin/visual-check.py`); `build` and `check` warn when the flattened board is too large for one screenshot. `references/workflow-loops.md` § Shareable design board owns the method |
| `bin/mockup-shots.py` | Screenshots a built mockup headlessly (Node Playwright, spec extracted in Python): `shell.png` plus one PNG per variant x persona x state with JavaScript running; exits 1 on any page error. `/sk:ship-mockup-before-after` names it in its real-app check |
| `bin/superspeed-analyse.py` | Turns one superspeed run directory into waste metrics and actions: idle capacity, slice imbalance, cache read/write ratio, inference concurrency, ownership leaks, duplicated reads, reconcile rework, dead slices, fan-out-worth-it, plus the log's own `INSTRUMENTATION GAPS`. Writes `analysis.json` |
| `references/session-performance.md` + `bin/session-performance.py` | End-of-session learning and analysis protocol (run once on Simon's go; the learning note records session coverage before archive) and local report helper; UUID registrations, bounded snapshots, atomic reports/addenda and hash-based review receipts, and `aggregate` + `reviewed-manifest` run the all-sessions pass. Runtime reports stay untracked under `~/.agents/logs/performance-reviews/`; no watcher or cloud dependency. Offline tests: `python3 bin/session-performance.test.py` |
| `hooks/view-focus-guard.py` (+ `hooks/view-focus-guard.test.py`) | PreToolUse Bash guard: denies a command that switches Simon's Herdr space, tab or agent, or brings a window or file in front of him, unless his newest message asks for that one; Herdr's own sound and toast notify him |
| `hooks/headless-agent-guard.py` (+ `hooks/headless-agent-guard.test.py`) | PreToolUse Bash guard: a headless `claude -p` / `codex exec` an agent starts outside the launcher function (a wrapper like `timeout`, a path, or a script that spawns it) must carry `AGENT_DELEGATED_WORKER=1`, or it counts as one of your sessions and its records are never swept |
| `hooks/ready-claim-guard.py` (+ `hooks/ready-claim-guard.test.py`) | PreToolUse Bash, worker briefs and next-input context flag dependency merge waits with immediate-integration guidance; a worker's merge hand-back (`hc send ... "ready: merge #N at <sha>"`, `queue #N at <sha>`, or a `REPORT TO ORCHESTRATOR:` ready line) needs a gate PASS in its ledger at that exact head and the branch's tier, else it is denied naming what is missing; `verify <sha> --ledger -` gives the orchestrator the same verdict on a worker's ledger (`references/parallelization.md` § Worker ready claims) |
| `bin/agents-link.sh` (+ `bin/agents-link.test.sh`) | Links the repo at `~/.agents` into each host: `CLAUDE.md`, `settings.json`, `rules/`, `output-styles/` and the `sk` plugin (a real folder, one link per skill) into `~/.claude`; `work/sk-*` into both agents; the Codex and shell dotfiles; copies `dotfiles/herdr-app/` into `~/.config/herdr-app` when Herdr is installed (a live edit is reported, never overwritten; `herdr-capture <worktree>` copies it back). `install`, `check` (exit 1 on drift) and `repair` (run by `hooks/config-status.sh` each session start). Never deletes a real file |
| `bin/config_events.py` (+ `bin/config_events.test.py`) | The config's event log and its source of truth: extracts hook errors and blocks, MCP start failures, tool errors and denials, skill runs, reference reads and config script runs from every transcript into untracked `state/config-events/events-YYYY-MM.jsonl` (allowlisted fields, own timestamps, stable ids, a pointer back), reading only the bytes appended since its last run. `update`, `query --kind K --since 24h`, `stats`, `freshness` (the pipeline's dead man's switch). Python standard library |
| `bin/config-metrics.py` (+ `bin/config-metrics.test.py`) | The usage scoreboard: scores every config part two-axis (reachable × used) from the local event log (`bin/config_events.py`, stdlib, no network), lists each guard's denials with its top 3 reasons, classifies dead/underused/erroring/instrumentation-gap/safety/stub, and writes an `--html` dashboard. Parts list comes only from `contracts/config_contracts.py` |
| `contracts/part_criticality.py` | Tags the parts whose low usage is expected — safety/compliance (warranted-dormant) and deliberate stubs (planned) — so the scoreboard never flags them as defects |
| `skills/sk/skills/agent-config-metrics-self-analysis/` | The `/sk:agent-config-metrics-self-analysis` skill — runs the local scoreboard and proposes a trigger FIX so a dead/underused part gets used, and a narrowing for a guard that denies legitimate work (never a removal by default). Proposes only |
| `skills/sk/skills/work-superspeed/` | The `/sk:work-superspeed` skill — cut a task into 3-5 exclusively-owned slices, dispatch them as parallel sessions, reconcile warm in the orchestrator, then analyse the run. Measured 2026-08-06: beat in-session subagents in all 4 configs and all 14 reps, by a fixed ~33s |
| `skills/sk/skills/agent-config-self-optimize-analysis-after-run/` | The `/sk:agent-config-self-optimize-analysis-after-run` skill — the end-of-session config learning on Simon's go: reads every message he typed this session, routes each learning through `/sk:agent-config-update`, and judges the run's partition and instrumentation |
| `skills/sk/skills/ship-mockup-before-after/` | `/sk:ship-mockup-before-after` — real product captures, versioned design targets and feedback inside the shared dashboard; approved target becomes implementation evidence reference |
| `skills/sk/skills/meta-subscription-load-balance/` | `/sk:meta-subscription-load-balance` — Simon names his subscriptions and reset times; records them in `~/.config/agents/subscriptions.local.json`, verifies provider rules online, reads live usage and lets `bin/subscription_balance.py` send workers to the quota that would expire unused first, with floors and reserve roles |
| `bin/session_rotate.py` (+ `bin/session_rotate.test.py`) | Restarts a long-lived shell-hosted agent (Orchestrator, Reviewer) in place on the same session id: checkpoint ack, `/compact`, `/exit`, `--resume <id>` in the same Herdr terminal, pickup confirmed; `machine_allocator.py fill` starts it detached when the process is 72 h old or holds 1536 MB; never kills, records each step in `state/quota/rotations.jsonl` (`due`, `rotate`, `start-due`). `restart-all` moves every Claude terminal on every machine to the installed Claude, configured model and effort in place, and verifies each from its transcript. Python standard library |
| `skills/sk/skills/meta-restart-all-sessions/` | `/sk:meta-restart-all-sessions` — one command restarts every Claude terminal on every machine onto the updated Claude and model, the Orchestrator last, each verified |
| `bin/subscription_switch.py` (+ `bin/subscription_switch.test.py`) | Moves every running agent on every Herdr machine to the new provider: checkpoint all, relaunch one at a time from resume notes (workers through `worker_launch.py`, the orchestrator through `agent_roles.py start`), close each old terminal only after its successor confirms; `overlays` applies the worker order everywhere. `rebalance`, triggered by the existing allocator fill event under Mac memory pressure and remote headroom, reuses that path for one same-provider project worker; isolated remote worktree and private note, no forced reset or new service. Python standard library |
| `bin/claude_login.py` (+ `bin/claude_login.test.py`) | Open visible trusted Claude login tabs across Herdr machines, verify each account, close owned login spaces and resume same-boundary account-copy prompts. Uses existing Herdr, Claude and Python. See `references/agent-hosts.md` § Fleet Claude login. |
| `bin/subscription_balance.py` (+ `bin/subscription_balance.test.py`) | Subscription balancer: urgency = usable headroom per hour to reset, floors with reserve roles, writes `workerProviderOrder` on a change; `status`, `apply`, `stop-pct`. Python standard library |
| `skills/sk/skills/orchestrator-status/` | `/sk:orchestrator-status` — the top-level orchestrator role over every Herdr space, local and remote: places through `bin/machine_allocator.py`, dispatches, tracks, answers with the grouped overview; never builds |
| `skills/sk/skills/ship-finish-line-merge-or-close/` | `/sk:ship-finish-line-merge-or-close` — takes named PRs Simon is almost sure of to a verdict: refresh onto main, still valid, prod data, ship gate, then MERGE, CLOSE or FLAG, then observe the intended outcome on production and loop fix PRs (`references/git-pr-deploy.md` § Shipping is not done); verdicts and outcomes in `bin/finish_line_ledger.py` |
| `skills/sk/skills/ship-merge-batch/` | `/sk:ship-merge-batch`; method in `references/git-pr-deploy.md` § Merging several PRs at once |
| `skills/sk/skills/ship-update-pr/` | `/sk:ship-update-pr` — brings one open PR current (head, whole-diff evidence, old-media removal, description, feedback, landing gate) by composing the owning ship skills |
| `skills/sk/skills/ship-preview-eyeball-with-prod-data/` | `/sk:ship-preview-eyeball-with-prod-data`; shared procedure in `references/testing-strategy.md` |
| `skills/sk/skills/work-preview-on-phone/` | The `/sk:work-preview-on-phone` skill — shares an existing stack in the orchestrator turn through `bin/phone_preview.py` (target under two minutes, no worker relay); puts a running dev server on your phone over Tailscale Serve (tailnet-private, never Funnel), binds the server to loopback first so the LAN cannot reach it, clears the silent cross-origin allowlist trap, and mints a dev-only API credential rather than widening production's. Any repo |
| `skills/sk/skills/work-isolate-environment/` | The `/sk:work-isolate-environment` skill — wires a project so this session's dev stack runs on its own lane of ports (`bin/port-slot.sh` allocates, this decides the per-project knobs). Any repo, personal or work, containerised or host-run |
| `skills/sk/skills/meta-report-standup-weekly/` | The `/sk:meta-report-standup-weekly` skill — the spoken Monday standup script, sourced from git + `gh` + Linear over a window rather than from you. Collapses commits into outcomes and refuses to call a draft PR shipped |
| `skills/sk/skills/plan-corroborated-data-verdict-ltv-cac-revenue-per-user/` | `/sk:plan-corroborated-data-verdict-ltv-cac-revenue-per-user`: a keep/delete/revert/turn-on question answered with one corroborated verdict per platform in the KPI frame (revenue per user, LTV to CAC), every number checked through every connector route and re-derived a second way |
| `skills/sk/skills/meta-verify-best-most-popular-approaches-online/` | `/sk:meta-verify-best-most-popular-approaches-online` — one UX or engineering choice checked online mid-task: a primary-sourced table of platform owners and the widest-adopted products, the majority counted and refuted, one recommended option; composes `/sk:plan-research` |

## Native Codex setup

Codex uses the same private configuration as
Claude Code. Keep editing the canonical files in this repo. Skills and native instructions are linked;
the launcher reads the connector registry and hook wiring directly. No manual copy or sync step exists
between the agents. Standalone ChatGPT conversations do not load files from your Mac.

### Install on a Mac

1. Install Codex (`dotfiles/Brewfile` carries the Homebrew cask, kept current nightly by `bin/deps_update.py`) and Python 3.11+ (`python3 --version`). The native hooks also find Homebrew Python when a GUI session starts with Apple’s older system Python. Use the existing ChatGPT login in
   `~/.codex`. Fill in `identity.local.json` (including `connectorRoots`) and your local connector registry roots.
   Set `ignoreProjectInstructions: true` only in a selected registry project file (`<root>/projects/<project>.json`) to suppress repo-provided instruction Markdown in new sessions; leave it absent or `false` for normal project docs.
2. Run `bash ~/.agents/dotfiles/bootstrap.sh`. It links skills and the native AGENTS.md into
   `~/.codex`. If an AGENTS.md already exists, review it first, then run
   `python3 ~/.agents/bin/agent_runtime.py install --replace`. This archives the old file once and
   creates the link. It never copies or changes authentication files.
3. Source the shell snippet described below. Its `codex` function uses
   `~/.agents/bin/codex-launch.py`; its `claude` function uses `~/.agents/bin/claude-launch.py`.
   Direct launcher invocation works without shell initialization. Start a fresh chat after changing
   `ignoreProjectInstructions`; a running chat retains text it already loaded.
4. In each Codex profile, open `/hooks` in the Codex
   terminal UI to review and trust the native dispatcher definitions. Do not bypass hook trust.
   The linked AGENTS.md provides the shared instruction entrypoint even before hooks are trusted.
5. From your project, run `~/.agents/bin/codex-launch.py mcp list`. If an OAuth connector says
   `Not logged in`, run `~/.agents/bin/codex-launch.py mcp login <server-name>` and select the correct
   account in the browser. Claude's OAuth session does not authenticate Codex.

Every Codex role uses the ChatGPT subscription in `~/.codex`, including work projects and reviews.
Codex's own inference has no API route, reviews included. Codex can call `pal` (one work Gemini key) inside
its boundary, the way Claude does. `identity.local.json` still selects work/personal service boundaries.
Read `references/agent-hosts.md` for billing enforcement and login recovery. The old `~/.codex-work`
API credentials remain unused and untouched. Set `AGENT_CODEX_BIN`
to an absolute executable only if the real Codex binary is not on PATH. `command codex` bypasses the
shell function and therefore bypasses connector projection; use the launcher for setup and diagnosis.

### Delegated model provider

Delegated workflows inherit the current chat's provider and reconcile stale saved plans before resuming;
GPT-orchestrated design slices use the Claude Fable tier (`fable` alias).
See `references/parallelization.md` for model consistency, dispatch fields and failure behavior.
The local `codex -p` shortcut starts a separate headless native Codex process, not Claude workers:

```bash
source ~/.zsh-work-codex.zsh
codex -p "Implement the assigned task"
```

Put `-p` or `--print` first to select print mode. Use `codex --profile <name>` for native profiles;
other native commands pass through unchanged. Pass `--model <openai-model>` to set it explicitly;
omitting it uses the OpenAI mid tier resolved live at dispatch. Claude chats keep every delegated
role on Claude; a GPT design slice uses `fable` through the dispatcher.

`bin/codex_print.py` provides the print-mode adapter; `bin/agent_setup.py` validates saved setup/model
choices. Workspace-write workers grant their checkout, both Git metadata directories and
`~/.agents/state`, with native outbound network access. `bin/capacity_probes.py` serves live,
allowlisted CPU and process reads over a private socket for that worker's lifetime;
failed probes still defer admission. It accepts no command execution or signals. No extra dependency
or credential is required. Existing ChatGPT authentication is reused; missing subscription access stops the run instead
of falling back to API billing. Model entitlement is checked by the real runtime, never inferred from fixtures.
Run `python3 ~/.agents/bin/agent_setup.test.py` for offline wrapper/dispatch/telemetry regression tests.

### What updates automatically

| Edit once | Consumers and pickup time |
| --- | --- |
| `rules/*.md`, `CLAUDE.md` | Claude's native loader; Codex's linked entrypoint and SessionStart context. Next session, or explicitly re-read during an existing conversation. |
| `skills/sk/` | Both hosts discover the same files through links. Restart if the skill catalog is stale. |
| `settings.json` hook commands | Claude's native hook loader; Codex's dispatcher reads the current wiring on each event. New event definitions require a process restart and native trust review. |
| Connector registry roots (`connectorRoots`) | Both launchers resolve `ignoreProjectInstructions` before a new process starts. Codex also projects connectors at launch; Claude's provisioner consumes the same loader output. Restart an existing chat after changing the instruction flag. |
| `identity.local.json` | Both hosts use the same project identity source. Restart Codex when changing service boundaries. |

Codex writes no copied rules or connector settings. Its per-profile `.agent-runtime/` receipt stores
only names it has managed, so removed registry connectors are disabled even if an older native
registration still exists. On-demand write connectors stay disabled. Unmanaged native connectors keep
their own settings. Project-specific metadata stays outside team repos; credentials stay in native stores.

Restart the **process**, not just a thread, after connector changes. An existing Codex app-server keeps
its initial MCP configuration. Review changed hook definitions when
Codex asks. Claude SessionEnd transcript metrics are not ported to Codex, and Claude's permission and
sandbox settings are not copied into another host.

### Verify or diagnose

```bash
python3 ~/.agents/bin/agent_runtime.py doctor --cwd /absolute/project/path
python3 ~/.agents/bin/agent_runtime.test.py
/usr/bin/python3 ~/.agents/hooks/config-contract.test.py
```

The doctor prints the matched registry project and expected credential home without exposing secret values.
Check authentication through the launcher's `mcp list`; declared/registered is not authenticated.
If instructions are missing, check for `AGENTS.override.md`, verify the native instruction link, and confirm
the session was started through the launcher. If hooks are absent, check `/hooks` trust. If CLI results differ from the
agent, check its credential home and restart the process through the launcher.

The tests use temporary homes and fake executables. They verify rule, hook and connector changes,
subscription billing, connector isolation, patch guards, installation, and preservation of credential files without model calls.
Native adapter details and verified upstream references live in `references/agent-hosts.md`.

## 🤖 Agent setup (run in order)

Existing-stack phone preview uses the installed, signed-in Tailscale CLI, curl, lsof, Node and the
project's existing Next binary. `bin/phone_preview.py` adds no package or service; resolve the project's
Tailscale route and follow `/sk:work-preview-on-phone`. Its tests use fake transports and processes.

Machine monitoring uses Python's standard library and the existing Herdr routes. No extra package,
service or secret is needed. Existing Linux sysstat records supply history; Mac and missing filesystem
history build from periodic snapshots. The existing nightly job and orchestrator heartbeat trigger
health passes. Commands and definitions: `references/machine-monitoring.md`.

### Preconditions — check first, install what's missing
- Native worktree hooks reuse Git and Python's standard library. Run `python3 bin/native_worktrees.test.py` offline; the shared settings wire both Claude events without an extra service.
- Temporary-ref receipts use the existing Git and Python standard library. Verify offline with `python3 bin/task_refs.test.py`; no package or service is added.
- PR inventory reuses Python and the GitHub CLI from the resolved connector route. Run `python3 bin/pr_status.test.py` offline; no new service or package is needed.
- **Scenario setup checker:** `python3 bin/scenario_preconditions.test.py` runs offline with the existing Python runtime. Walk collectors and tables stay local to the project.
  `python3 hooks/scenario-handoff-guard.test.py` checks the next-input adapter. Existing native hook setup activates it; it adds no runtime dependency.
- **macOS** with Xcode Command Line Tools (`xcode-select -p`), so `/usr/bin/python3`, `git` exist.
- **GitHub CLI** `gh` installed and authenticated **as your personal account** — verify: `gh auth status`
  (must show your account). If not authenticated, tell the user to run `gh auth login` — do not proceed.
- **Node 24** via `nvm`: run `nvm install 24 && nvm alias default 24` once.
  Source `bin/node-runtime.zsh` as described in step 2 so terminal and agent shells use the
  same installed Node 24 patch, including commands run from project subdirectories.
  The gauntlet app needs no manual install: `bin/workflow-dashboard.py` runs `npm ci` in
  `apps/gauntlet` before starting it whenever `package-lock.json` changed since the last install.
- **uv** (Astral's Python runner) for Python Playwright tests: `uv --version`; on Mac install with `brew install uv`; the remote user-space bootstrap installs it without sudo.
- **ripgrep** (`rg`) on the non-login PATH. The remote user-space bootstrap installs the upstream-SHA-verified binary when missing; an existing user-space install is sufficient.
- **Username:** `settings.json` hook commands use absolute `$HOME/...` paths. If your `settings.json`
  still carries a hardcoded home dir, repoint the paths at your own `$HOME`: `sed -i '' "s#/Users/<olduser>#$HOME#g" ~/.agents/settings.json`.

### Steps
1. **Clone the repo into `~/.agents`.**
   - If `~/.agents` does **not** exist yet: `git clone https://github.com/skowalskidev/dotagents.git ~/.agents`
   - If `~/.agents` **already exists** (the skills CLI installs third-party skills into `~/.agents/skills`, which the allowlist `.gitignore` leaves untracked): **back up first and confirm with the user before running:**
     ```bash
     cp -R ~/.agents ~/.agents.bak-$(date +%Y%m%d)   # backup
     cd ~/.agents && git init && git remote add origin https://github.com/skowalskidev/dotagents.git
     git fetch origin && git checkout -f main         # ASK THE USER — overwrites tracked config files
     ```
   - Then run `bash ~/.agents/dotfiles/bootstrap.sh`: it does steps 2–4 and 6 below (the safe, idempotent parts) and prints a fail-loud checklist of the rest. The steps below are what it automates, plus the human-judgment parts (secrets, shell edits) it leaves to you.
2. **Link the config into each agent, then wire the shell snippet.** The repo at `~/.agents` is the
   single source of truth. Codex reads `~/.agents/skills` natively. Claude Code keeps `~/.claude` as
   its runtime home, so `bin/agents-link.sh install` links what it reads there: `CLAUDE.md`,
   `settings.json` and `rules/` as links, and `~/.claude/skills/sk` as a real folder holding a copy of
   `plugin.json` plus one link per skill (the shape both the CLI and the desktop app load). It also
   wires machine-local `work/sk-*` plugins into both agents and links the dotfiles below, leaving any
   real file in place:
   ```bash
   bash ~/.agents/bin/agents-link.sh install
   bash ~/.agents/bin/agents-link.sh check     # exit 0 = every link in place
   git config --global core.excludesFile ~/.gitignore_global
   ```
   The SessionStart hook `hooks/config-status.sh` runs `agents-link.sh repair` on every session, so a
   new or renamed skill, or a `settings.json` Claude Code rewrote as a real file, is relinked and named.
   Restart open Codex sessions after first wiring so their skill catalogs refresh.
   Ensure this exact line is present in **both** `~/.zprofile` and `~/.zshrc` (append if missing — ask the user before editing their shell files):
   ```bash
   [ -f "$HOME/.zsh-work-codex.zsh" ] && source "$HOME/.zsh-work-codex.zsh"
   ```
   For Node 24, append this line to `~/.zshenv`, `~/.zprofile` and `~/.zshrc`, after existing
   PATH or nvm setup. Preserve existing shell content; create `.zshenv` if absent. An explicit
   request to fix shell runtime selection authorizes this wiring.
   ```zsh
   [ -f "$HOME/.agents/bin/node-runtime.zsh" ] && source "$HOME/.agents/bin/node-runtime.zsh"
   ```
   Verify `node --version` and `command -v node npm npx` in fresh `zsh -lc` and `zsh -c`
   shells from home, a repository and its subdirectory. Expect v24 and one nvm bin directory.
3. **Make the hooks executable** (git preserves the bit, but ensure it): `chmod +x ~/.agents/hooks/*.py ~/.agents/hooks/*.sh ~/.agents/.githooks/*` — the `.githooks` ones too, or a non-executable `commit-msg` silently no-ops while reading as enforcement.
   The connector-first hook uses `settings.json` for browser-family tools as well as navigation; GitHub media routing and empty-lookup setup live in `references/connectors-setup.md`; verify with `python3 ~/.agents/bin/connector_fallback.test.py`. Expect `OK` with temporary registry fixtures only.
4. **Install tooling + enable the secret-scan gate** (see [§ Staying in sync](#staying-in-sync-no-daemon)):
   ```bash
   brew bundle --file ~/.agents/dotfiles/Brewfile     # codex, gitleaks, jq, ffmpeg, pillow, uv, ripgrep
   git -C ~/.agents config core.hooksPath .githooks    # secret gate + conventional-commit gate
   npm install -g playwright                           # Node Playwright, found by bin/node_playwright.py in `npm root -g`
   npx playwright install chromium                     # its matching Chromium
   uv run --with playwright playwright install chromium  # Chromium for the Python Playwright tests
   ```
   Node Playwright drives `bin/visual-check.py` (the visual hand-off check), `bin/mockup-shots.py` and
   `bin/design-board.py`; without it they exit 2 with `SETUP: Node Playwright not found`. The global
   install lives under the active nvm Node 24 patch, so after `nvm install` of a newer patch re-run the
   two `npm`/`npx` lines (or install with `--reinstall-packages-from=current`).
   `bin/mockup-shell.test.py` and the browser cases of `bin/workflow-dashboard.test.py` import Python
   Playwright: run them as `uv run --with playwright python3 bin/mockup-shell.test.py`.
   The standard dashboard criterion requires the Python binding and runs through uv offline, so
   missing browser dependencies fail setup rather than silently skipping browser assertions. The
   remote bootstrap installs the binding at the Node Playwright version and caches its browser.
   The SessionStart sync-reminder hook is already wired in `settings.json` (no separate install). There is
   **no sync daemon** — syncing runs at task completion or on demand via the `/sk:agent-config-sync` skill.
   Keep the existing nightly job installed with `python3 ~/.agents/bin/nightly_learning.py install`
   on macOS; it also runs Herdr maintenance. On Linux, `dotfiles/cloud-setup.sh` enables the existing
   cleanup timer. Verify `python3 ~/.agents/bin/herdr_update.py run --force`: expect `ok` or a safe
   `deferred` result while workers run. See `references/remote-machine-setup.md` § Automatic Herdr updates.
5. **Install the third-party skill packs** (intentionally NOT tracked here — they're other people's
   repos, ~1.6 GB, and reinstallable):
   ```bash
   ~/.agents/bin/install-third-party-skills.sh
   ```
   It clones `gstack`, `impeccable` and `agency-agents` and prints the two `/plugin marketplace add`
   commands for Anthropic's own skills and the official plugin marketplace, which Claude Code
   installs itself. `--check` reports without changing anything. The URLs live in that script, so
   setup no longer stalls on a question the user has to answer. `references/skill-stack.md` says which
   pack is stacked on for which task shape, and records the adoption number each had to clear.
6. **Add the per-worktree lane state to the global git excludes.** `~/.gitignore_global` is machine-local
   and deliberately not tracked here, so this line does not survive a rebuild on its own. Without it,
   `bin/port-slot.sh` leaves an untracked `.claude-slot.json` visible in every repo it runs in, including
   work repos teammates can see:
   ```bash
   git config --global core.excludesFile "$HOME/.gitignore_global"   # already set on this machine
   grep -q '\*\*/.claude-slot.json' ~/.gitignore_global || printf '\n**/.claude-slot.json\n' >> ~/.gitignore_global
   ```
   Global rather than per-repo on purpose: one line covers every repo, personal and work, with no
   per-repo setup and nothing in anyone's committed `.gitignore`.
7. **Nothing to install for usage pacing.** The `statusLine` in `settings.json` records the plan reading and a
   checkpoint arms its own one-shot resume timer (`references/usage-limits.md`). On Linux, user linger must be on
   (`loginctl enable-linger $USER`) so the `systemd-run --user` timer fires while logged out.
8. **Secrets — see the next section. Stop and ask the user; do not fabricate.** Local prefixed-token entry uses `python3 ~/.agents/bin/set_secret.py /absolute/secret.env KEY prefix`; no additional install. Verify the helper offline with `python3 ~/.agents/bin/set_secret.test.py` (synthetic values only).
9. **Verify (idempotent checks — all should pass):**
   ```bash
   /usr/bin/python3 ~/.agents/hooks/config-contract.test.py  # every criterion passes
   find -L ~/.agents/skills/sk -name SKILL.md                 # lists the canonical skills through the link
   readlink ~/.zsh-work-codex.zsh                            # -> $HOME/.agents/dotfiles/zsh-work-codex.zsh
   git -C ~/.agents status --short                           # clean working tree
   ```
   `config-contract.test.py` is the one that matters: it re-checks the other two, the hook wiring,
   the JSON validity, the secret gate and the doc claims. Neither suite states a pass COUNT here —
   a hardcoded count drifts, and a stale one teaches the next agent to accept a wrong number.

The production-data preview skill uses the existing `sk` link and project connector setup. It adds
no dependency or credential. Start a new session if its name is absent from the skill catalog.

### Secrets to recreate (ask the user — never fabricate)

Native worktree receipts add no credential. They record file digests and ownership under ignored
mode-600 `state/native-worktrees`; file contents never enter hook output. Project `.worktreeinclude`
controls existing local setup-file copies within the same repository.

Temporary-ref receipts add no credential. Their owner, repository identity and OIDs stay in ignored
mode-600 `state/task-refs` files; they are runtime evidence, not setup secrets.

The phone-preview helper adds no credential: it uses the existing Tailscale login through the resolved
project route and keeps state/logs outside the project with mode 0600.

PR inventory uses the existing repo-scoped GitHub CLI login; it adds no credential or secret store.
These live **outside** this repo and are **not** committed. Prompt the user for each; never invent one.
- The hidden-entry helper adds no credential to recreate. Give its absolute target from the existing route's `secret.path`; never read the clipboard or put the value in a command. Details: `references/connectors-setup.md` § Secret homes.
- Scenario setup checks reuse existing project connector routes. They add no credentials; keep fixture collectors and observations outside tracked config.
  Exact-draft handoff packets also stay project-local under `.context/scenario-handoffs/` and contain file references and hashes, never credential values.
- Subscription logins: `~/.agents/bin/agent_runtime.py subscriptions` prints one fix line per CLI (Claude Code, Codex) that lost its subscription login, and `hooks/config-status.sh` runs it at every session start on every machine.
- `~/.codex/` contains the Codex ChatGPT login. Check `~/.agents/bin/codex-launch.py login status`; if missing, run `~/.agents/bin/codex-launch.py login` and complete ChatGPT sign-in. Never recreate API-key auth for workers or reviews.
- `~/.claude.json` — Claude Code's main config (MCP servers, OAuth). Reconfigure MCP servers with `claude mcp`.
- The connector registry roots (`connectorRoots` in `identity.local.json`): local data, never in this repo. Restore them from your own backup or rebuild them with `/sk:setup-connectors`; the `connectors/*.example` templates show the shape.
  Connector-first checks add no credentials. Restore optional `dashboardHosts` metadata with the private registry records.
- `pal` holds one work Gemini key in `~/dev/tools/pal-mcp-server/.env`. Declare the `pal` route in the work registry root (`references/connectors-setup.md`, Model-API keys); until then the guard denies every `mcp__pal__*` call.
- Firebase / service-account keys — referenced by path in `CLAUDE.md`; ask the user to place them.
- Connector credentials (work), set up per project by **`/sk:setup-connectors`** (see `rules/connectors.md` + `references/connectors-setup.md`). All live OUTSIDE this repo. Each connector route carries the exact recreate steps in its `auth.steps`; those are the source of truth, not this list:
  - `~/.config/gcloud-work/` — the WORK gcloud config home. Keeping it separate from the default `~/.config/gcloud` (personal) is what stops the work account and its ADC leaking into personal projects. Recreate with the steps in your work connector routes (`connectors/provider.json.example` shows the shape; `references/connectors-setup.md` documents it).
  - An org key directory for work projects that share a credential: one shared `.env` (keys that reach several projects, e.g. a platform management token) plus one `<project>.env` per project. Each repo and worktree `.env` is a symlink to its project file. The directory and the recreate steps are in each work connector route's `secret.path` and `auth.steps`.
  - `~/.config/firebase-mcp/work-dev/`, `~/.config/firebase-mcp/work-prod/` — stub project dirs. `firebase mcp` has no `--project` flag, so the project and the account both come from the dir (`.firebaserc` + the configstore's per-directory entries). Pinning them there is what stops a worktree drifting the target.
  - `~/.config/firebase-keys/work-prod-readonly.json` — read-only (IAM viewer) prod key. Regenerated on demand with `gcloud`; GCP IAM is the source of truth, so there is no secret store to restore from. Steps are in the `firebase-prod` entry.
  - Stripe CLI profiles in `~/.config/stripe/config.toml` (`stripe login --project-name=work-sandbox|work-prod`, plus a personal profile per that project's stripe route). Note `work-prod` grants FULL live keys — nothing mechanical makes it read-only. `[default]` is a work profile, so personal repos must always pin `--project-name=`; the guard enforces it.
  - **No secret store of this config's own.** Every local credential above is minted on demand from its connector's `auth.steps` and kept `chmod 600` outside this repo. Keys a project already keeps in its Supabase Vault are read in place through vault-pointer routes; nothing is restored from a vault, and nothing to recreate here beyond running those steps.

### Agent boundaries
- **Do without asking:** read files, run `config-contract.test.py`, `git status`/`log`, `readlink` checks.
- **Ask the user first:** `git push`, package installs, `chmod` outside `hooks/`, editing `~/.zprofile`/`~/.zshrc`, the overwrite in step 1 (Case B), anything that creates or reads a credential.
- **Never:** commit a secret; fabricate a credential/token/key/URL; add third-party skills or runtime data to this repo.

## Staying in sync (no daemon)

The GitHub repo is the single source of truth. Syncing is **event-driven / on-demand — there is no
background sync daemon** (deliberately, to avoid idle CPU; there is no scheduled job):

- **One source of truth locally:** `~/.agents` *is* the git working tree, so every config file lives in
  exactly one place. The one file that used to live outside (`~/.zsh-work-codex.zsh`) is a **symlink**
  into `dotfiles/`. `git -C ~/.agents status` checks working-tree sync; branch completion follows
  `rules/config-repo.md`.
- **Automatic audit and repair:** the `hooks/config-status.sh` SessionStart hook loads the standing
  self-healing policy, even with a clean tree. Every task queues a bounded audit; the active session
  fixes evidence-backed config issues, validates, merges, syncs and cleans up without repeat approval.
  Existing intake and finish hooks retain that work; no manual entry-skill call is required.
  The startup hook reports uncommitted, unpushed and unpulled changes for ownership-aware resumption. It
  also kicks off a detached `git fetch` at most once every 4 hours, purely to keep `@{upstream}`
  fresh across machines. That fetch never blocks session start and is not a background process.
- **The sync itself:** the **`/sk:agent-config-sync`** skill (reviews the diff, secret-scans, writes a
  conventional commit, pushes) — or the one-shot script `bash ~/.agents/dotfiles/sync-config.sh`.
- **Completed branches:** keep **Settings → General → Pull Requests → Automatically delete head
  branches** enabled in this config's GitHub repository (`delete_branch_on_merge=true`). Each config
  task also removes its finished local branches and verifies the remaining refs. Project repos get the
  same through `bin/merged_branches.py sweep --apply` at session end, and `dotfiles/bootstrap.sh` sets
  `git config --global fetch.prune true`. Active or blocked
  work retains an owner and next action.
- **Two secret gates, both blocking:** the allowlist `.gitignore` + a **`gitleaks`** pre-commit hook
  (`.githooks/pre-commit` → `dotfiles/secret-scan.sh`, with a credential-format grep fallback when
  gitleaks isn't installed). Install gitleaks via `brew bundle --file dotfiles/Brewfile`.

## Not tracked (and why)
- **Secrets/credentials** and **runtime data** (`projects/`, by far the largest, holding conversations + auto-memory; `tasks/`,
  `sessions/`, `telemetry/`, `shell-snapshots/`, `logs/`, `cache/`, `backups/`, `plans/`, `monitor/` (daily
  health snapshots), `history.jsonl`,
  `config.json`, …) — excluded by the allowlist `.gitignore`.
- **Third-party skills** (`skills/gstack`, `impeccable`, `agency-agents`) — reinstallable, each its own
  git repo (~1.6 GB total), plus the `skills/*` symlinks into `.agents/`.
  Two stale gstack copies were removed on 2026-08-04, reclaiming 1.7 GB: `gstack.bak` (same HEAD as
  `gstack`, byte-identical once its dereferenced symlinks were compared) and `.gstack-backup` (an older
  HEAD, but one reachable from `origin/main`, so re-clonable rather than unique). Keep it that way: a
  snapshot of a public repo is not a backup, it is a copy of something upstream already has.
- **Plugins** (`plugins/`) — marketplace clones, reinstallable.
- **Work skills** (`work/sk-work/`, reached via the symlink `skills/sk-work`) — job-specific, so
  they stay out of a repo that is otherwise portable across machines and jobs. Untracked by OMISSION
  from the allowlist rather than by an ignore rule: `/skills/*` and the top-level `/*` already cover
  both paths, so nothing had to be added and `git add -A` cannot stage them.
  **⚠️ This directory is unversioned and backed up by nothing.** A bad edit or an `rm` is
  unrecoverable. A work skill's own SETUP doc may capture a one-time provisioning that nobody will
  reconstruct from memory, so copy it somewhere before touching it. It is also outside the repo's
  secret scanning, which is only acceptable because it is never pushed.
  Consequence for this README: the repo is Simon's config source of truth for everything **portable**,
  not literally everything under `~/.agents`.
- **`~/.agents/state/gauntlet-projects.json`, `~/.agents/state/gauntlet-server.json`** — the gauntlet
  app's plan registry and server receipt (pid, port, startedAt). Machine-local runtime state, excluded
  by the allowlist like the rest of `~/.agents/state/`.
- **`~/.agents/port-registry.md`** — which local dev port each session holds. Machine-local runtime
  state by definition (ports are a property of this machine, not of the config), so the repo carries
  the path and the protocol while the contents stay out. Already excluded by the allowlist, since a
  new top-level file is ignored unless it is opted in.
- **`~/.agents/state/local-capacity/`** — the three heavy-work leases (`lease.json`, `priority-lease.json`, `lease-3.json`), simulator claims and dev-stack leases (`stacks.json`). Machine-local runtime state, excluded by the allowlist; an interrupted or orphaned owner remains visible until its resources are inspected and explicitly released, unless the lease is provably dead (owner gone, command group empty, no simulator), which admission, `status` and `watchdog` release automatically. Optional untracked `bridge.json` lists absolute legacy BSD lock paths for a mixed deployment.
- **`~/.agents/.session-root/`** — one line per session id: the root its plan and ledger live in. Machine-local, pruned after 14 days once the session is learned from (`bin/session_learning.py prune-state`).
- **`~/.agents/state/session-learning/`** — one JSON record per session the end-of-session learning covers; every cleanup path reads it. Machine-local, never committed.
- **`~/.agents/state/ledger-archive/`** — monthly gzip archives of compacted intent-ledger entries, decisions, obligations and plan sections, one folder per repo, plus `typed/<project>/<session>.typed.jsonl.gz`, each idle session's typed messages (`bin/state_retention.py`). Machine-local, never committed; read with `zcat`.
- **`~/.agents/state/session-reaper/`** — the reaper's debounce stamps, locks, simulator snapshots and `log.jsonl` (last 1000 runs). Machine-local.
- **`~/.agents/state/herdr-update/`** — installed/latest Herdr versions, last outcome, verification time, lock and last 200 outcomes. Machine-local; no credential or new secret to recreate.
- **`~/.agents/logs/isolate-runs.jsonl`** — one line per `bin/port-slot.sh` run, so the next run in a
  worktree is better aimed than the last. Machine-local, self-trimming to 200 lines, and excluded by the
  allowlist. Reading it is step 6 of `/sk:work-isolate-environment`.
- **`<worktree>/.claude-slot.json`** — the lane and discovered port map for ONE worktree, deliberately
  living inside that worktree so deleting it deletes the state. `port-slot.sh` verifies it is ignored
  before writing, using Git's private `info/exclude` when the global rule is absent or overridden.
  Fresh clones and linked worktrees keep it out of source snapshots without changing a project's
  committed `.gitignore` or global Git configuration. Tracked metadata is refused, not overwritten.
- **`<worktree>/.context/<slug>-plan.md`, dashboard HTML, mockups, evidence and dashboard runtime receipt**
  — the task's durable-across-restart record and derived view. They stay together until the work is
  finished and promoted; removing the approved worktree deletes all of them and stops its verified viewer.

## Security posture

See `rules/security.md`. The provenance rule there is the primary control, plus one behavioral rule:
never surface a secret VALUE into the chat, an artifact, or a commit — using a secret (a path passed
to a tool, a key loaded into a program) stays allowed; the value becoming visible is the line. The
only mechanical credential layer left is `permissions.deny` in `settings.json` — Edit
tamper-denies on `~/.ssh`, `~/.aws`, `~/.gnupg` (an Edit rule covers every file-writing tool),
enforced by the harness with no model vote.

Two read-blockers were removed as theatre: a secret on this machine is reachable by design, so a guard
that pretends otherwise buys false confidence and friction, nothing else.
`hooks/security-guard.py` was RETIRED on 2026-08-04 after falsely blocking four ordinary commands in
one session — it matched a command's TEXT, so naming a sensitive path was indistinguishable from
reading one.
`hooks/crown-jewel-read-guard.py` was removed on 2026-08-29 — a verb matcher any obfuscation
(`cd ~/.ssh && cat id_*`) or interpreter (`python3 -c "open(...)"`) walked straight through, whose
`firebase-keys` read-deny also blocked a plain metrics key and broke the self-optimization tooling.
Both are recoverable from git history but should not be restored: the defect is structural, not a
matter of narrower patterns. Never build another read-blocker.


## Path scoping — why no rule here uses `paths:` frontmatter

`paths:` globs work in a project's `.claude/rules/`, but are **silently ignored at user level** in
`~/.agents/rules/` — reported twice (anthropics/claude-code #21858 Jan 2026, #57722 May 2026),
neither closed with a stated fix.

`rules/ui-conventions.md` carried them until 2026-08-04, which meant it never loaded at all. The
scoping failed open in the wrong direction: the UI rules reached Claude on exactly zero UI tasks,
and nothing surfaced it, because a rule that does not load looks identical to a rule that is being
followed.

Always-on costs ~1.5KB a session. That is the cheaper failure. The project-level pattern in
a personal project (a nested `CLAUDE.md` importing the same rule) is the fix when scoping is genuinely
needed; at user level there is no equivalent, so those rules just load, each with a scope line at
the top telling Claude when to skip it.

## Changing the config
When your agent config changes (this `CLAUDE.md`, a hook, an `sk` skill, `settings.json`),
commit it here: `git -C ~/.agents add -A && git -C ~/.agents commit -m "..."`. Never commit a secret — the
allowlist `.gitignore` + belt guard it; scan staged content before pushing.

### Screenshot reviews and PR evidence

Invoke `/sk:ship-screenshot-changes` for changed surfaces, conditional states, responsive evidence and
before/after PR evidence. `bin/pr-evidence.py` composes every posted pair and side-by-side video from one
template; it needs Pillow and ffmpeg (`brew bundle --file dotfiles/Brewfile`). No secret is required.
Generated reports and source captures stay in the project's private `.context/` directory. The config
contract suite runs the renderer's and the template engine's offline tests.
