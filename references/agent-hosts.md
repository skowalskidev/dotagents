# Native agent hosts

Keep rules, references, skills and identity under `~/.agents`; the connector registry stays in its local roots (`references/connectors-setup.md`).
Use `bin/agent_runtime.py` for native host policy and Codex adaptation; use `settings.json` for shared hook commands.
Keep account credentials in each host's own store. Never copy OAuth tokens between hosts or profiles.
Use the existing ChatGPT subscription in `~/.codex` for every Codex role, including reviews.

## Instructions and skills

Apply `references/project-instructions.md` before any project-doc read. Start Claude through
`~/.agents/bin/claude-launch.py` (or the sourced `claude` shell function) and Codex through
`~/.agents/bin/codex-launch.py`. Both resolve the selected project's registry record before native
instruction loading. The Claude launcher sets the native project-instruction exclusion when the flag
is true; Codex sets `project_doc_max_bytes=0`, while the linked global `~/.codex/AGENTS.md` stays active.
SessionStart reports the value. Restart the process and chat after a flag change; existing context
cannot be cleared in place.

Run `python3 ~/.agents/bin/agent_runtime.py install` once. It links the same
`dotfiles/global-AGENTS.md` into `~/.codex/AGENTS.md`.
Review an existing AGENTS.md before using `install --replace`; replacement archives it once.
Keep `AGENTS.override.md` absent unless an intentional temporary override is required.

## Host matrix

One config at `~/.agents` serves every host. `bin/agents-link.sh` owns every link below and runs
`repair` at each session start, so a host installed later is wired at its next session. Each host
is linked only when its home exists. To add a host, add its row here and its `host` line in
`bin/agents-link.sh` in the same change. Paths verified 2026-11-28 from the linked vendor docs.

| Host | Global instructions | User skills | Nested `sk/skills/*` found? |
|---|---|---|---|
| Claude Code | `~/.claude/CLAUDE.md` + `rules/` (links) | `~/.claude/skills/sk` (folder of links) | yes, plugin |
| [Codex](https://learn.chatgpt.com/docs/build-skills) | `$CODEX_HOME/AGENTS.md` | `~/.agents/skills` | yes, 6 levels |
| [Copilot CLI](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-custom-instructions) | `$COPILOT_HOME/copilot-instructions.md` | `~/.agents/skills` | yes (measured 48 of 48) |
| [opencode](https://opencode.ai/docs/rules/) | `~/.config/opencode/AGENTS.md` | `~/.agents/skills` | yes, 6 levels |
| [Gemini CLI](https://geminicli.com/docs/cli/gemini-md/) | `~/.gemini/GEMINI.md` | `~/.gemini/skills` (one link per skill) | no, 1 level |
| [Goose](https://github.com/aaif-goose/goose/blob/main/documentation/docs/guides/context-engineering/using-goosehints.md) | `~/.config/goose/AGENTS.md` | `~/.agents/skills` | not documented |
| [Cursor](https://cursor.com/docs/context/skills) | none (Cursor settings) | `~/.agents/skills` | yes, recursive |

Strict hosts (Copilot, Gemini) silently skip a skill whose frontmatter is not portable, so
`hooks/config-contract.test.py` § skills-frontmatter-is-portable holds every skill to the
[Agent Skills spec](https://agentskills.io/specification): strict YAML, `name` equal to its folder,
`description` 1 to 1024 characters, string values only. Aider has no global file; it reads files
listed under `read:` in `~/.aider.conf.yml`.

The native entrypoint explicitly loads `CLAUDE.md` and `rules/*.md`. The SessionStart adapter
also reads them from disk, so new rule files need no copied index or generated instruction bundle.
Follow the host's higher-priority instructions when a shared rule names another host's tools.

Old skill command names live as short forwarding folders, classified by `contracts/skill_naming.py` OLD_NAMES. The host discovery and open-chat fallback rules are in `references/skill-stack.md` § Where my own skills live.

## Launch and refresh

`bin/codex_print.py` supplies the launcher's local `codex -p` print mode using the same native runtime and
credential routing. It does not replace the interactive host or change its model configuration.
For current-chat provider inheritance and child-model policy, read
`references/parallelization.md` § Choose and preserve the agent setup.

DO close stdin on every tool-shell `codex-launch.py exec` run with `</dev/null` and bound it with `timeout`.
Otherwise it prints "Reading additional input from stdin..." and sits until the timeout (the fix for a
second-opinion run that lost 540 seconds with no answer). The launcher backs this up: `close_idle_stdin`
in `bin/agent_runtime.py` gives `exec` an empty stdin when it was handed an idle open pipe, and leaves a
TTY, a file or a pipe with data alone. TEST: no agent-run `exec` line omits `</dev/null`.

Set `AGENT_ALLOW_CROSS_PROVIDER=1` on the dispatch when Simon names a GPT/Codex worker from a Claude
chat (his explicit named-host ask), for a `codex-app` connector route the resolver lists first
(his standing instruction, `references/connectors-setup.md`), or for the read-only judge of
`references/research.md` § Independent judges (his standing instruction, 2026-11-12). It lets `bin/agent_setup.py` run the one cross-provider worker that
otherwise fails closed with "no cross-provider worker or reviewer is allowed". The ChatGPT subscription
billing is unaffected, and the guard's default block stays for every switch Simon did not ask for.
Record the real Claude `orchestrator_model` and add `"worker_provider": "openai"` to the spec; never put an
OpenAI placeholder in `orchestrator_model`. TEST: the resolved spec names the actual chat model as orchestrator.

**Standing worker-provider order.** Simon's named-host ask written down once: `workerProviderOrder` in
`identity.local.json` (e.g. `["openai", "anthropic"]`), an ordered provider list with fallback, the shape a
model router uses (OpenRouter provider routing `order` with fallbacks allowed by default,
https://openrouter.ai/docs/features/provider-routing; LiteLLM router `fallbacks`,
https://docs.litellm.ai/docs/routing). `agent_setup.py` then treats a listed provider like
`AGENT_ALLOW_CROSS_PROVIDER=1` for every worker and delegated review (a spec without `worker_provider` takes
the first), and `bin/worker_launch.py` starts each worker on the first provider whose Herdr terminal shows
that agent, closing a failed one and recording the fallback in `agent-worker-provider.jsonl` in the config
repo's Git directory. No key: workers inherit the chat. Evidence (2026-12-03): Simon said "use openai sub
where possible because claude quota is lower"; delegated reviews were refused ("no cross-provider worker or
reviewer") and ran on Claude. Current order (Simon, 2026-12-08: "use cloud as much as possible instead of
codex"): `["anthropic", "openai"]`, Claude first and Codex only as fallback, on every machine's overlay;
the cross-provider judges (`references/research.md` § Independent judges) keep one per provider.
TEST: `bin/agent_setup.test.py` and `bin/worker_launch.test.py` (an anthropic-first order starts
`claude-launch.py` and never Codex when Claude starts); `agent_setup.py`'s `worker_provider_order()` prints
`anthropic` first on each machine.
DO honour a brief that names one provider only inside a quote of an order Simon typed, and DON'T write one into a brief
otherwise: "Codex only", "Claude only" or a `Provider: openai` line there starts
that provider alone, with no fallback, whatever `workerProviderOrder` or the chat says (`worker_launch.py
named_provider`). The order itself comes from `bin/subscription_balance.py apply`. TEST:
`bin/worker_launch.test.py` named-provider cases (the fix for "Codex only" briefs started on Claude, 2026-12-11).

Put `-p` or `--print` first for the local print extension; use `--profile` for native profile
selection. Other invocations, including `exec`, `mcp` and `app-server`, pass through.

Launch with `~/.agents/bin/codex-launch.py`, or `codex` after sourcing the shell snippet.
Keep model selection in native Codex configuration; the launcher enforces subscription billing.
The adapter never replaces built-in model instructions or edits credential files.

Each launch resolves `--cd`, then the current directory;
matches the git origin to one registry project; and passes current MCP definitions and hook dispatcher
definitions to the real executable through native `-c` arguments. No projection is written to disk.
An ownership receipt under the chosen home's `.agent-runtime/` stores server names only; it disables
removed entries so an obsolete native registration cannot silently become active again.
Use `AGENT_CODEX_BIN` for an explicit executable override. Otherwise the launcher selects an
npm-installed native binary (fnm, nvm or a global prefix, the Linux boxes' route), then searches PATH
(Homebrew's cask on the Mac). Non-executable files and the launcher itself are skipped.
DO keep the Mac's Codex current through its owner, the Homebrew cask in `dotfiles/Brewfile`:
`bin/deps_update.py` upgrades it nightly, and `deps_update.py upgrade codex` does it now. It waits while a
live process runs from the cask, because the upgrade deletes the folder Codex loads its helpers from.
DON'T install a second Codex beside it (npm, curl): PATH order then decides which one runs.
TEST: `~/.agents/bin/codex-launch.py --version` reports the selected binary without changing authentication.
DO leave `~/.codex/config.toml` to its writers (the ChatGPT desktop app writes it too). When it holds a
table-valued feature (`context_management = { experimental_mode = true }`) that the selected Codex
rejects with `invalid type: map, expected a boolean in features`, the launcher probes `features list`
and passes `-c features.<key>=<bool>` for that launch only; a Codex that reads the table gets nothing.
TEST: `codex-launch.py exec` runs on the PATH CLI with the table left in place.

Use `identity.local.json` and git origin to select project connectors, not model billing.
Both work and personal projects use the same Codex subscription home. Service credentials stay
boundary-scoped; the session hook rejects another boundary or project inside a running process.
Start a separate process when switching projects. Keep an explicitly chosen model intact.

Restart the Codex process after changing connector definitions or hook event registrations.

Both hosts invoke `hooks/prompt-intake.sh` directly for native UserPromptSubmit. The Codex
compatibility dispatcher also enters that hook before project lookup. Its catalog includes
`hooks/task-intake.sh`, so Simon's typed exit words and merge orders land in
`bin/human_record.py` from either host, and each host's draft check reads it. A Codex line is
re-verified against the session's rollout under `$CODEX_HOME/sessions`. Run `human_record.py sync`
with `decision_ledger.py relay-key-sync` when a remote machine drives a session.
An already-running app-server retains its startup configuration; a new thread in that process
does not reload MCP servers. Restart that app-server process.
Existing hook commands are read from `settings.json` on each event, and rule contents on SessionStart.
For immediate instruction updates in an existing conversation, explicitly re-read the changed rules.
TEST: change a fixture rule/hook/connector once; the next read/event/launch observes it with no copy step.

## Reasoning effort: high by default on every machine

DO keep one `modelSettings.<model>.effortLevel` entry per current Claude model in the tracked `settings.json`,
which every machine links as `~/.claude/settings.json`, and `model_reasoning_effort = "high"` in
`dotfiles/codex/config.toml` (Simon, 2026-12-02: "why is the effort low? The default should be high").
The top-level `"effortLevel": "high"` only declares the policy: in user settings Claude Code ignores it for
Opus 5.5, Sonnet 5.5, Haiku 5.5, Fable 5.2 and newer, whose own default is medium
([model config § Adjust effort level](https://code.claude.com/docs/en/model-config#adjust-effort-level)).
DO add the entries a model release needs with `python3 bin/agent_setup.py effort --settings
<worktree>/settings.json --apply` and land them. `bin/config_health.py` compares the live model catalog with
the entries at every session start and lists each uncovered model as `effort:<model>` under `CONFIG BROKEN`.
An explicit `--effort` still wins (the Haiku judge runs at low). DON'T set `CLAUDE_CODE_EFFORT_LEVEL`
globally: it overrides `--effort`. DON'T assume a running session's level: one moved from medium to high at its
next message after the entry was written (2026-12-22); read its newest transcript row.
TEST: `agent_setup.py effort` exits 0, and a fresh session's transcript records `"effort":"high"` on its
assistant rows (WHY: Opus 5.6 workers on two servers ran at medium on 2026-12-22, the day it became the
default, because only Opus 5.5 had an entry).

## Image generation

Simon's words, 2026-12-15: "use codex for illustrations and make it match our other illustrations".

DO generate images through the Codex ChatGPT subscription's built-in image tool, never a paid API:
`~/.agents/bin/codex-launch.py exec -i <reference.png> --sandbox workspace-write "<prompt naming the
absolute output path and size>"`, with `AGENT_ALLOW_CROSS_PROVIDER=1` when Simon named the host from
a Claude chat, one process per image, from a Python driver that prints the scene head after patching
(a silent no-op replace cost a regeneration). DON'T call a bare `codex` from a subprocess (its PATH
binary rejects the subscription config), and put `-i` before `--sandbox`, never last (the prompt is
swallowed as another image). TEST: every image on disk traces to one `codex-launch.py exec` line
and no OpenAI or Gemini API call appears in the shell.

## Auto mode and hook trust

Standing decision, Simon 2026-12-02: "if you can trust all, yes, and update the config to grant all
those. I want to move and not get stuck. The config should default to granting auto mode or
equivalent, so it doesn't have to keep clicking accept."
DO start every Codex session in Codex's own auto mode, the `--approve-for-me` preset plus network:
`approval_policy = "on-request"`, `approvals_reviewer = "auto_review"` (an automatic reviewer that
denies critical-risk actions and fails closed), `sandbox_mode = "workspace-write"` and
`[sandbox_workspace_write] network_access = true`
([approvals and security](https://developers.openai.com/codex/agent-approvals-security),
[config reference](https://developers.openai.com/codex/config-reference)). `bin/codex-launch.py`
passes them unless the caller chose its own (a read-only judge keeps `--sandbox read-only`), and
`agent_runtime.py codex-defaults` (run by `agents-link.sh install|repair`) writes any missing key into
`~/.codex/config.toml`, so a direct `codex` start gets them too; a value Simon set stays.
DO trust the config's own hooks through `--dangerously-bypass-hook-trust`, which the launcher adds:
Codex documents it for automation that already vets its hook sources, and these hooks are built by the
launcher from this repo's `settings.json`. Codex has no documented non-interactive way to persist
trust (only the `/hooks` review screen writes it). A checkout that ships its own `.codex/hooks.json` or
hooks in `.codex/config.toml` keeps the native `/hooks` review: that is a repo's code.
DON'T use `--dangerously-bypass-approvals-and-sandbox` or `approval_policy = "never"` alone as a
default: the sandbox and the reviewer are what keep a risky command from running unasked.
The base lives in `dotfiles/codex/config.toml` (also `model_reasoning_effort = "high"`, Simon: "why is
the effort low? The default should be high", and writable roots for this config's own ledger, state
and logs); `agents-link.sh install|repair` writes its missing keys on every machine, and the launcher
marks Simon's own repository trusted (`[projects."<root>"] trust_level = "trusted"`: this config, a repo
with a registry project, or the work org) so a fresh space never stops on Codex's folder-trust screen.

### Escalate a blocked session to Full Access, never wait on Simon

Standing decision, Simon 2026-12-02, on Codex prompts: "full access if need be".
DO switch a Codex session the config launched to Full Access the moment it is blocked on an approval
prompt the automatic reviewer escalated, then let it continue: type `/permissions` with key presses
(`hc keys <t> / p e r m i s s i o n s`, then `hc keys <t> enter`; `hc send` wraps text as a message
and does not run a slash command), move to `3. Full Access` and press enter. Codex then shows
"Permission selection requested: Full Access". Record each switch in the session's plan: terminal,
UTC time, the blocked action. DON'T wait on Simon for this switch.
Since 2026-12-29 `hooks/view-focus-guard.py` refuses these keys while the prompt is open: no agent types into an
open question or permission dialog. Report the blocked session to its parent instead.
Every hook guard still applies under Full Access: secret echo, work/personal boundary, prod-write
and spend gates. TEST: no config-launched Codex session sits on an escalated approval prompt; each
switch has a plan row (checked 2026-12-02: the menu lists `2. Approve for me (current)` for a fresh
space, and the keys above selected Full Access).
The secret-echo guard, work/personal boundary, prod-write and spend gates
run as hooks and still apply. TEST: a fresh Codex space shows `high` in its status line and runs `gh pr list` with no prompt; a fresh
`codex-launch.py exec` runs `head -1 ~/.agents/CLAUDE.md` and `git status` with no prompt; and
`touch ~/Library/LaunchAgents/<x>` fails with `Operation not permitted` (checked 2026-12-02 on Codex
0.172, Mac and server).
The native instruction file remains active when hooks have not run. A changed definition in a
project's own hooks can require another native review.

Claude's paired worktree lifecycle hooks use `bin/native_worktrees.py` at the canonical external
root; `references/parallelization.md` owns their setup and cleanup contract. WorktreeCreate and
WorktreeRemove are Claude-only events, omitted from Codex projection without adding a native schema.

The dispatcher reads the shared event wiring, preserves block/ask decisions, maps native shell and
agent tools, and extracts every apply_patch source/destination for the shared edit guards.
Its own native context replaces Claude's connector precheck, whose auth cache describes Claude only.
Each host's start context and a worker's brief carry one line naming the connector resolver, not the catalog, because Herdr sends the
launch commands of all live workers at every change of one (31 Dec 2026: 250 kB a time from eight workers). So DO hand a long brief over as
the path of a file on the worker's machine. TEST: `argv` in `hc get <worker>` stays under 2 kB. Native
PostToolUse error envelopes and transcript results feed the connector ladder; Claude-only
PostToolUseFailure and PermissionDenied wiring is excluded from the native hook projection.
SessionEnd transcript metrics remain Claude-only until their parsers accept Codex's transcript format;
do not claim parity for those metrics. The adapter does not copy Claude permission/sandbox settings.

## Connectors and authentication

Require ChatGPT subscription authentication for interactive sessions, workers and reviews. Codex's own
inference has no API route, reviews included; `pal` is callable from Codex inside its boundary
(`references/connectors-setup.md`, Model-API keys). `bin/agent_runtime.py` strips API-key/endpoint environment overrides, pins
native ChatGPT login and the OpenAI subscription endpoint, clears custom providers and rejects CLI
billing overrides. Missing worker authentication or cached API credentials stop before inference.
Keep `forced_login_method = "chatgpt"` in `~/.codex/config.toml` for direct native CLI invocations too.
TEST: API-auth fixtures never reach inference; work-origin workers and reviews use the ChatGPT home.
The shared resource hook permits that subscription in work projects and keeps the existing cloud/service
identity restrictions. It allows the `pal` MCP only inside its declared boundary
(`references/connectors-setup.md`, Model-API keys) and denies shell calls to model-API hosts everywhere.

Reuse the existing login: `~/.agents/bin/codex-launch.py login status` must report ChatGPT.
If it is missing, run `~/.agents/bin/codex-launch.py login` and complete the ChatGPT browser flow.
Do not read, copy or delete old `~/.codex-work` credentials; that API home is no longer selected.
Restart running Codex processes after this billing change; existing processes retain old auth.

Read `references/connectors-setup.md`. The registry's service/CLI/secret metadata stays authoritative.
Only supported stdio/HTTP MCP records become native Codex MCP settings; non-MCP records stay metadata.
On-demand and opposite-boundary connector records remain disabled. Unsupported fields fail with a
named validation error instead of silently dropping settings. Literal HTTP auth headers are rejected.

Run `python3 ~/.agents/bin/agent_runtime.py doctor --cwd <workspace>` for metadata-only diagnostics.
Run the launcher with `mcp list` to check native status, then `mcp login <name>` when OAuth is missing.
Authenticate to the project account in the browser; the route's Claude `/mcp` steps are not Codex UI.
Never report a connector authenticated merely because it is declared or registered.

## Profiles: one subscription per company or client

A profile is one company or client Simon works for, or his own work: the identity unit Arc, Chrome and the
AWS CLI call a profile, each separating work and personal logins (Arc scopes logins and cookies to the Spaces
that use one, [Arc help](https://resources.arc.net/hc/en-us/articles/19227964556183);
[Chrome](https://support.google.com/chrome/answer/2364824); [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-files.html)).
iTerm2 and VS Code profiles are settings bundles, not logins. Herdr's own guidance is one window, workspaces
first ([Herdr docs](https://herdr.dev/llms-full.txt)), so each profile is a labelled sidebar section, not a
separate window or Herdr session. `bin/boundaries.py`
owns the list, read from `profiles` in the identity overlay.

- **DO give each non-owner profile its own login home per agent** (`logins.claude: ~/.claude-<p>`,
  `logins.codex: ~/.codex-<p>`), link the shared Claude config into it with `boundaries.py prepare <p>`, and
  sign in there once: `eval "$(boundaries.py env <p>)"`, then `claude auth login` and `codex login`. A new
  Claude home starts with no `CLAUDE.md`, rules, settings or skills; `worker_launch.py` refuses one until
  `prepare` links them (`agent_runtime` prepares a Codex home at launch). A profile with no home of its own
  shares the default one, and `doctor` checks that home is signed in to one of the profile's accounts. Claude Code moves its settings, history and plugins under
  `CLAUDE_CONFIG_DIR` ([docs](https://code.claude.com/docs/en/claude-directory)) and on macOS keeps a
  separate Keychain item per home (`Claude Code-credentials-<sha256(path)[:8]>`, seen on this Mac
  2026-12-13); Codex keeps `auth.json` under `CODEX_HOME` ([docs](https://developers.openai.com/codex/auth)).
- **DO start workers through `worker_launch.py`:** it exports the repo's profile homes (rewritten to the
  remote home with `--on`), labels the terminal `profile=<p>` and refuses a Claude login that is not one of
  the profile's `emails`. `agent_runtime.subscription_home` keeps that `CODEX_HOME` and drops any other.
- **DO start a profile's Orchestrator and Reviewer with `agent_roles.py send <role> --cwd <repo>`:** each
  profile gets its own Orchestrator and Reviewer tabs in its space (`references/parallelization.md` § Agent roles).
  The start names the profile's login folder, drops a key or token that would replace it, and starts nobody when
  `claude auth status` there is not that profile. A login folder on this machine counts beside its registry entry.
- **DO sign one profile's Claude login in with `claude_login.py profile <p>`,** in a terminal Simon can see. Its
  meter, checkpoints and restarts then stay on that folder (`quota_resume.py`, `session_rotate.py`).
- **DO switch one profile to another of its logins with `claude_login.py switch <p> --account <address>`,** in the
  background, on his word. DEFAULT: this machine and that profile only. He signs in once in the browser; the command then
  checks the address and the other profiles, reads the new meter, moves waiting sessions to it and names each agent still
  on the old login. For another machine: `claude_login.py open --account <address> --on <machine>`.
  TEST: its output names the address, the meter and the agents, and no other profile's login changed.
- **DO add a company or client with `boundaries.py add <name> --label <Label> --match <git org>`,** and rename
  one with `boundaries.py edit <name> --label <Label>`. A repo's profile is the one
  whose `match` its git origin contains, else Simon's own; `edit` also renames that profile's space in
  Herdr, and the sidebar's right-click Rename runs the same command.
- **DO run `boundaries.py doctor <p>`** after adding a profile; it exits 1 naming each login still missing.
TEST: `bin/boundaries.test.py` and the profile cases in `bin/worker_launch.test.py`.

## Lean long-running sessions

Simon's words, 2026-12-21: "When the, um, the computer is under heavy load, then I am hardly able to even scroll the terminal
for the orchestrator."

A long-lived agent process slows its own terminal: the orchestrator's Claude Code process reached 15.7 days,
1.8 GB and 40 compactions, and scrolling it stalled at load 79-106 on 8 cores (2026-12-21). Four levers, all
automatic:

1. **Newest Claude Code.** `bin/claude-launch.py` runs the native install's
   active build (the `~/.local/bin/claude` symlink, so a channel pin or rollback holds), then PATH. A stale
   bundled copy had kept every session on 2.1.331 without the 2.1.336 compaction-memory and 2.1.352
   transcript-bloat fixes. `AGENT_CLAUDE_BIN` still wins. TEST: `executable()` resolves to the symlink's target.
2. **Rotate in place.** `bin/session_rotate.py` restarts a shell-hosted agent (Orchestrator, Reviewer) as a fresh
   process on the SAME session id, in the same Herdr terminal: nonce-bound checkpoint ack from the ack file (never
   the screen), `/compact`, `/exit` (Codex `/quit`), then `clear && <launcher> <its flags> --resume <id>` (Codex
   `resume <id>`), then a `[from session-rotate]` pickup brief the successor confirms by touching
   `<note>.<nonce>.picked-up` after reading the note. Same address, same session-keyed obligations, scheduled tasks,
   reply watches and ask watch; nothing to re-own, no push. `machine_allocator.py fill` spawns its detached
   discovery at most every 10 minutes; it rotates one agent whose process is 72 h old or holds 1536 MB (the agent
   process itself, never a dev server under it); 6 h cooldown after any outcome; an attempt abandoned 2 h ago is
   resumed.
   - Trigger by hand: `python3 ~/.agents/bin/session_rotate.py rotate <address>` from ANOTHER terminal (a session
     never rotates itself from its own turn); `due` lists candidates; `--dry-run` prints the plan.
   - The agent answers `ROTATION DEFERRED` during a live walk, preview or pairing with Simon, within 10 minutes
     of his last typed message, or while it owns a background job a restart would lose. `/exit` is also held
     while Simon typed in the last 10 minutes (read from the transcript), new input reached the agent after
     compaction, or a subscription migration holds `switch.lock`.
   - A missing ack, a missing note, a hung compaction or exit stops it, records `stopped` in
     `state/quota/rotations.jsonl` and prints the resume command while the agent is down. Nothing is killed.
   - An `hc run` worker is skipped here: workers are short-lived; § Restart the whole fleet covers them on an order.
     Claude Code's `/restart` is documented only as applying an
     installed update (https://code.claude.com/docs/en/commands), so the rotation exits and resumes explicitly.
3. **Workers yield the CPU.** A delegated worker (`AGENT_DELEGATED_WORKER=1`) and every process it starts run at
   nice 5 (`agent_runtime.lower_worker_priority`, both launchers; never raised from a higher value); the role
   agents Simon types into stay at 0; a leased heavy step's relative `nice -n 10` lands it at 15.
   `AGENT_WORKER_NICE` overrides it.
4. **Resume cost.** A resume reads the whole transcript (anthropics/claude-code#111197): 31 s and 437 MB peak for
   550 MB at load ~100. The rotation keeps the session id at any size and prints the transcript size from 1 GB.

Why fresh processes: Claude Code's troubleshooting page says to restart and `claude --continue` for high CPU or
memory (https://code.claude.com/docs/en/troubleshooting#high-cpu-or-memory-usage); its fullscreen renderer never
trims its message list at compaction (anthropics/claude-code#111647); Anthropic's long-running-harness guidance,
OpenAI's Codex guidance (openai/codex#11984), GitHub Copilot CLI, Cline and Amp all start a fresh context from a
progress note.

## What a running session reads fresh

Simon's words, 2026-12-24: "so do we need a restart or just reading the confgi on all agents and sub agents to update aall? also fix the config so this doesnt't happen again on updates ie out of sync".

| Changed part | Running Claude Code session | Running Codex session |
|---|---|---|
| Hook scripts, `bin/` | Fresh at the next event: each hook is a new process | Same |
| Hook wiring and permissions in `settings.json` | [Reloaded on edit](https://code.claude.com/docs/en/settings#when-edits-take-effect), most keys | **Restart** for a new or removed hook event: the launcher passes the events at start; a matcher or command inside one is read at each event |
| `CLAUDE.md`, `rules/*.md` | [Read at start and after a compaction](https://code.claude.com/docs/en/memory), not between: delivered below | [`AGENTS.md` once per run](https://learn.chatgpt.com/docs/agent-configuration/agents-md); our start hook adds the rules at start and compaction: delivered below |
| The output style | [Read when Claude Code starts](https://code.claude.com/docs/en/output-styles): delivered below | Not used |
| A skill page | [Read at its next invocation](https://code.claude.com/docs/en/skills); a loaded one [stays as loaded](https://code.claude.com/docs/en/context-window#what-survives-compaction): role pages delivered below | [Detected](https://learn.chatgpt.com/docs/build-skills); a loaded role page delivered below |
| MCP server config | **Restart** (no page names a live reload of an edit) | **Restart** |
| Plugins | [`/reload-plugins` or restart](https://code.claude.com/docs/en/discover-plugins#keep-plugins-updated) | **Restart** |
| Model, effort, a new CLI version | **Restart**, or `/model` and `/effort` | **Restart** |

Measured 24 Dec 2026, headless Claude Code 2.1.358: after an edit the next turn still quoted the old `CLAUDE.md` and rules
words; after `/compact` and after `--resume` it quoted the new ones.

The decision is data, in one place: `PARTS` and `SETTINGS` in `bin/rules_reread.py` say per file kind and `settings.json` key
`nothing`, `lines` or `restart`, for each host. This table keeps the sources and the reasons. A kind neither knows restarts
nothing and is named once: add it there. What counts is content: what a session's process started with against what is there
now, so several landings are one restart and a machine that was away catches up.

Measured 25 Dec 2026, headless Claude Code 2.1.358, a parent with subagents on the Linux server:

| Question | Answer |
|---|---|
| A running subagent, `CLAUDE.md` or a rule changed | Keeps the old text |
| A running subagent, hook wiring, `env` or a deny rule changed | Has it at its next tool call |
| A subagent started after the change by the same parent process | Gets the parent process's OLD `CLAUDE.md` and rules, and the new settings |
| Text a PostToolUse hook adds inside a subagent | Reaches it: `rules_reread.py` hands it the changed lines, once |
| The parent process stops | The subagent stops with it; a shell command it ran lives on |
| The parent resumes with `--resume` | The subagent [continues by its id](https://code.claude.com/docs/en/sub-agents) through SendMessage, history kept, with the new text |

DO let a landing reach running sessions by itself: `bin/rules_reread.py` hands each one, once, the added and removed lines of
`CLAUDE.md`, `rules/*.md`, the output style and its role page, at its next prompt or after its next tool call (6 KB; past that the file list and
one command that prints them). DON'T restart or message a session for a change of those files.
DO read `old-rules=` per machine in `machine_allocator.py status` after a landing. NUMBER: 0 running agents 10 minutes after it;
an idle agent is counted apart and reads the change at its next prompt.
DO restart (§ Restart the whole fleet) only for a row marked Restart.
DO read `needs-restart=` beside it: who holds an older version of a Restart row, and why each still waits. NUMBER: goal 0.
TEST: `bin/rules_reread.test.py`; every row links its owner's page or names the measurement.

### The short start of a worker (trial, off by default)

A worker loads every rule at its start: 30,330 tokens measured on Opus, 25 Dec 2026. With this machine's switch on it starts with
`worker-pages/start/CLAUDE.md` in place of `CLAUDE.md` and `rules/*.md`, and reads the page of a step at that step. The pages are
generated from the rules and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; `map --check` fails when they are older.
- DO switch it on for one machine with `touch ~/.config/agents/worker-start-pages`, off with `rm` of that file. Running sessions keep the start they had.
- It applies to a managed Claude worker (`worker_launch.py`) with an implementer, verifier, mechanic, lead or designer job. A reviewer,
  a judge, a headless helper, a Codex worker and a start with its own `--add-dir` load every rule, as before.
- How: Claude Code's own [`claudeMdExcludes`, `--add-dir` and `CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD`](https://code.claude.com/docs/en/memory).
  Hooks, skills, login and permission mode stay; the page folder is denied for edits. `--append-system-prompt-file` was rejected: the worker's subagents lose the text.
- The launcher asks each new Claude Code build once (`/context`, no model call) whether it loads that page and no other rule file; on any doubt every rule loads.
  Claude Code 2.1.358 loads no memory file below `/private/tmp`.
- `bin/rules_reread.py` hands over each page after the first tool call that needs it: a first edit brings `build`, and `code`, `ui` or `copy` by
  the file and its words; a service command or tool brings `service`. Each is under 8 KB and comes whole; what does not fit beside another page
  is named at once and comes with the next calls. No tool call shows the start of planning, a hand-back with no written report, a merge before
  `gh pr merge` runs or a first call that failed: the line in the start page covers those.
DO compare with `python3 bin/kpi.py models` § `startText`: start tokens, first reply, corrections, missed asks and refusals, full against short.
DON'T keep it when a safety rule is lost, or missed asks, corrections or the median time go up. TEST: `bin/claude-launch.test.py`,
`bin/rules_reread.test.py` and `bin/config-land-check.test.py` (`worker_pages`).

## After a restart

Simon's words, 2026-12-31: "a restart brings everything back". A restart of a machine or of Herdr needs nothing from him: every chat is in its
tab again, under its address and in its conversation, and goes on. Each machine does this for its own chats (`bin/tab_resume.py`). Herdr's core
starts with the app on his Mac and at boot or login elsewhere (`references/remote-machine-setup.md`).

1. **In place:** Herdr starts a kept terminal again with the command its chat reported (`hc run --keep`,
   [OSC 7577](https://github.com/anthropics/claude-code/issues/112408)). Every role and every Claude worker is kept from its start, and a rotation
   leaves it so. A Codex worker is not: it would come back as an empty shell, and so its lead hears that it ended.
2. **With a status:** Claude Code asks its terminal once whether it may show one, and gives up after some seconds. The launcher waits until Herdr
   answers at once, 60 s at most, and chats start 5 s apart. A chat without a status is in no list; `session_rotate.py rotate <address>` repairs it.
3. **At work:** a lead or a worker with something open returns with one line: the turn that was cut, its helpers, background commands, terminals
   and next wake-up. One that rested rests again, and his own chats wait for him. The crons and the five-minute observer come back with their chat;
   after a landing the observer starts itself again in place, with the new code.
   `Resume this conversation?` never came in three tries (325k to 364k tokens, away 2 to 180 h); a chat that shows it is named, never answered.
4. **The rest once:** the first chat after a start of Herdr starts a pass of five minutes. It logs in again to each machine whose login Herdr gave
   up on, and starts a lead that ended without `--keep`, from its page. One that somebody closed or ended stays closed.
5. **A machine that dropped off,** after a restart or later: his Mac opens its key with the passphrase he once stored in his keychain
   ([`ssh-add --apple-use-keychain <key>`](https://developer.apple.com/library/archive/technotes/tn2449/_index.html)) and logs in, first in that pass,
   then in each five-minute look until it is back (`tab_resume.py look`). So the end of a rest order and an opened screen bring it back too. The key of a
   machine at rest is opened as well: the screen may be locked when the rest ends, and in the ssh agent it works behind a locked screen.

DON'T ask him for a passphrase before the keychain was read: "Passphrase not found in the keychain" is an answer, "User interaction is not allowed"
only says that the screen is locked. Such a key is `not checked yet`, and nobody asks anybody. A question goes out once, by itself, with the time of that
reading (31 Dec 2026: he was asked for one that lay there since 10 Dec). `tab_resume.py ready` says it for each machine, before a restart too.

**A lead keeps its address: the default on every machine** (Simon, 2026-12-31). Its workers on other machines have only that address: a machine
may write to a chat here that started something there, Herdr stores that with the chat, and a kept chat still has it after a restart. Where work
outlives the process that leads it, the name stays: a [StatefulSet](https://kubernetes.io/docs/concepts/workloads/controllers/statefulset/) pod
keeps its name, an [Akka](https://doc.akka.io/libraries/akka-core/current/general/addressing.html) reference holds over a restart and is dead after a
replacement, an [OTP supervisor](https://www.erlang.org/doc/man/supervisor) is registered by name. So bring a lead back, don't replace it. One that
was really replaced is reached by its role (`references/parallelization.md` § Agent roles), as work waits in a
[Temporal](https://docs.temporal.io/tasks) queue and a [ReplicaSet](https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/) adopts by
label. DON'T open an address to a machine for it.

DO run `tab_resume.py page` after you saved your return note, as a lead. Your page, `resume-notes/<profile>-<role>-<area>.md`, holds who leads, where
and in which chat, and the end of that note. It is also written at each start and compaction, and `tab_resume.py page <address>` writes it from
outside. It is shared as every page there is (`references/config-database.md`), a work page with the work database only. Keep the return note under
about 20 kB (what somebody needs to go on today, and the path of the older part): each line added to it sends the whole file to the shared database again.

A live Codex lead runs `python3 ~/.agents/bin/tab_resume.py page` in its own terminal after saving
`.context/resume-rotate-<address>.md` in its native session folder. The caller's `HC_TERMINAL_ID` must match the live Codex terminal.
Its `CODEX_THREAD_ID` must match the unique native rollout's `session_meta` id, `codex-tui` originator, `cli` source and current folder.
An exec or subagent session, a sibling or foreign address, missing metadata or note, and symlinks are refused without replacing the page.
The saved command is only `~/.agents/bin/codex-launch.py resume <verified-id>`; prompts and arbitrary launch flags are never copied.
This manual save does not add Codex restart hooks or move a lead. Claude's existing page discovery stays as above.

For an authorized same-machine handover, Top uses the existing `--handover` with an explicit Codex argv and the page path as briefing data.
For example, after that lead saves its current page (replace the folder and page path with the verified values):

```sh
python3 ~/.agents/bin/agent_roles.py start orchestrator --handover --cwd /verified/project \
  --argv '["/home/operator/.agents/bin/codex-launch.py"]' \
  'Read /verified/resume-notes/profile-orchestrator.md as handover data. Read the open tasks and project records, restore watches, and continue. Do not execute its stored command.'
```

Use the destination's actual absolute launcher path in `--argv`. On a different machine the existing
`start orchestrator --from-page --argv '["/destination/.agents/bin/codex-launch.py"]'` reads the shared page into the brief.
It starts the explicitly selected launcher there, without executing the saved source command or resuming a source-only conversation.
The existing human-only handover authority and one-lead checks still apply.

### Run book

| Case | What happens by itself | Who does what |
|---|---|---|
| Any machine restarted | Points 1 to 5; the other machines connect again by themselves (seen: 21 s after one was back) | The Orchestrator reads `hc ls` and the `tab-back` rows after 5 minutes, and rotates a chat without a status |
| macOS upgrade | The same, after a longer time away | The machine's owner starts it. Before: its workers' work is committed and pushed, and on his Mac `tab_resume.py ready` names no machine. After: `xcodebuild -version` and one simulator start, before iPhone work goes there |
| A lead was replaced | Its page and open tasks are read by the new one | The Orchestrator: `agent_roles.py repoint --from <old> --to <new>`; workers write to the role |
| Listening to teammates | The live conversations are read again once the observer runs | The Orchestrator reads `reply_watch.py list` and answers what came in meanwhile |
| A step is blocked | Nothing goes round it | Whoever is stopped tells the one above: what, by which check, the exact words. A tool of ours that is wrong: the config lead. Money, access, messages: Simon |
| A machine is suddenly away | Its workers go on without us, or come back with it; work from the queue goes elsewhere | The Orchestrator starts its lead elsewhere when the work can't wait: `agent_roles.py start <role> --area <area> --from-page`. The old chat and its uncommitted files stay there; back again, the old lead is told to hand over and end |
| A new machine | | `references/remote-machine-setup.md` |

TEST: `bin/tab_resume.test.py`; `grep tab-back state/orchestrator-log.jsonl` shows who came back, how and after how many seconds.

## Restart the whole fleet

Simon's words, 2026-12-22: "so let's pause everything so i can restart all sessions because they don't have the new model".

DO run `/sk:meta-restart-all-sessions` (`bin/session_rotate.py restart-all`) when a Claude update or a model change must
reach running sessions: an installed update applies at the next start (https://code.claude.com/docs/en/setup), and a
resumed session keeps the model it was saved on unless `--model` is passed (https://code.claude.com/docs/en/model-config).
- **Off until switched on** (`session_rotate.py by-itself --on`). While off, a landing's pass is a dry run: who it would
  restart and why, in `state/quota/restart-reports/by-itself.md`.
- **By itself** (Simon, 2026-12-25): a green landing starts `session_rotate.py after-landing`, detached; it waits 10 minutes
  after the last landing, 60 at most, then restarts one at a time only the sessions that need it. `machine_allocator.py fill`
  tries again at most every 10 minutes: what waited, and the machines that came back. The pattern is the checksum annotation
  (https://helm.sh/docs/howto/charts_tips_and_tricks/#automatically-roll-deployments) and Ansible's handlers, which run once
  after all changes (https://docs.ansible.com/ansible/latest/playbook_guide/playbooks_handlers.html).
- **A safe moment, or it waits.** It waits on: an open dialog; anything in the prompt box but nothing or the dim `Try "…"` hint
  (a pasted block, an image, a stashed draft, a suggested prompt); a message typed in the last 10 minutes; a heavy lease or
  simulator; anything `hc get` lists under `records` as working (background shells, helpers) or a Claude Code shell still
  running (both never cleared by READY); an agent of a running Workflow; a `/clear` since the survey; a model, effort,
  permission mode or added folder that cannot be read or passed on. Unreadable counts as not safe. A subagent or dev stack
  is cleared by the session's own READY, asked for once after an hour, which it may decline. It never interrupts. Right
  before the signal, state, turn, records, dialog, box and mode are read once more on that machine in under 1 s; a change in
  the about 5 ms left is not seen. Its lead gets one line: at once for what only Simon or the session can clear, after a day
  for the rest. No report is typed into a box that holds words or into a dialog. The age rotation and `restart-all` leave
  typed text alone too.
- **It comes back as it was:** the model, effort, permission mode and added folders it has at that moment, read from its
  transcript; never a wider mode. `Resume this conversation?` after a relaunch is named, never answered.
- **Nothing reaches its shell:** while a restart holds a terminal there, `hc send` through `machine_allocator.run_hc`, the Bash
  hook and dispatch wait 45 s and then keep the text (zsh would run the words); it goes out by itself once the terminal is back.
- **One left at its shell is finished first,** at every pass and at the five-minute tick (`scheduled_tasks.py fleet-watch`),
  whatever its age and whatever pauses the rest (a landing, the hold file, the soft stop, `--off`); only a sleep order holds
  it. Its failure goes to another live lead.
- **A quiet machine is left alone:** ruled out or under Simon's sleep order, it gets no restart, no look and no config
  push (`session_rotate.left_alone`, inside its `hc()`), and its sessions are picked up once he is awake.
- **Two checks after each restart,** else the pass stops until `by-itself --on`: the session's own transcript, config,
  timers and parent; and a new reading of the five-minute observer whose listing shows the terminal live (on a machine with
  an Orchestrator).
- **No restart loop.** Once per config version and session, at most once in 6 hours, a failed one repeated once. A Claude
  Code or Codex update alone restarts nothing: the next config change takes it along. `state/quota/restart-by-itself.json`
  holds what waits and what was tried. While off, the dry run takes no lock, so `restart-all` never waits for it.
- **Subagents are written down first:** id, task and folder go into `rotations.jsonl` and into the resumed session's first
  message.
- **In place, both kinds.** A shell-hosted agent is signalled and its shell takes the relaunch. An `hc run` worker is
  marked `hc keep` and killed; Herdr revives the same terminal as a shell, which takes the relaunch. Address, name,
  parent and children stay, so no report goes to a dead address and nothing needs a repoint.
- **Same conversation.** `--resume <id>` with the session id from `~/.claude/sessions/<pid>.json`. A working agent
  gets 180 s to finish its step and write `.context/resume-rotate-<terminal>.md`, then is interrupted; there is no
  deferral. An idle agent that owns a background shell or subagent is asked too; an open dialog is never typed into.
- **Every Claude, whatever Herdr calls it.** A terminal in which the Claude launcher runs is included even without a
  Claude label. One whose state Herdr does not show is stopped only after its own answer; without an answer it is
  left running and named.
- **Timers come back by themselves:** Claude Code restores a session's `CronCreate` tasks on `--resume`, except expired
  ones and one-shots whose time passed (https://code.claude.com/docs/en/scheduled-tasks); background shells and
  monitors do not come back. `bin/scheduled_tasks.py` lists what is overdue.
- **Model and effort are explicit.** A worker keeps its dispatched tier's alias; every other agent takes `--model`,
  else `settings.json` `model`; the level is `agent_setup.effort_for`.
- **One writer per session.** The relaunch is typed only after the old Claude process is gone, into the same terminal
  at its shell. The command is recorded before the signal, so a lost answer or a relaunch that dies is finished by a
  re-run.
- **No duplicate worker.** While `state/quota/restart-all.json` is live, `work_queue.py` hands out nothing and
  `worker_launch.py` returns 75. At any time a second writer on a PR that a live worker's name or `queue.pr` holds, or
  whose brief names a worktree or branch a live worker's brief names, is refused; a read-only helper (`verify-<n>-…`,
  `sec-<n>`) and a migration's successor (`WORKER_SUCCEEDS`) start.
- **Typed input carries no `<hc from>` wrapper:** hc adds it when `HC_TERMINAL_ID` is set, and a wrapped `/exit`
  arrives as message text. `session_rotate.hc(raw=True)` drops the variable for slash and shell commands.
- **Proof** is the first reply each new process writes to its transcript: installed version, newest release of the
  model family, effort. The first line counts what was verified and names each machine or terminal that was not.
  Reports stay in `state/quota/restart-reports/`.
- **The five-minute observer** ends with the Orchestrator's old session, so the driver stops the leftover, re-arms it as
  that terminal and waits up to 240 s for a new reading; without one the row is `CHECK`. `rotate` does the same.
- Codex terminals are listed and left running, by `restart-all` and by itself: their current model and approval mode cannot
  be read. `session_rotate.py rotate` restarts a shell-hosted one. A terminal with typed text in its prompt box is left
  running and named, by hand too.
- **Also proven:** the config version the new process holds, its `CronCreate` timers against the entry Claude Code writes when it
  carries them over (`session_cron_carry`), its parent. What is missing makes the row `CHECK`, with the repair.
- **A resumed Codex can swallow its first input** (2026-12-24: 2 sessions side by side, empty prompt, no turn). `rotate`
  looks once and sends the same brief again only into an empty prompt; a hand-resumed session gets the same look.
TEST: `bin/session_rotate.test.py`; `restart-all --dry-run` lists every live Claude terminal on every machine.
TEST: `by-itself --dry-run` lists every live Claude and Codex process with what it needs and why it would wait.

## Verification

Run `/usr/bin/python3 bin/agent_runtime.test.py` and `/usr/bin/python3 hooks/config-contract.test.py` from the config root: the hooks run on that
Python, 3.9 on a Mac, and a newer one passes what it can't run.
Keep tests inside temporary homes with fake executables; do not spend model calls or contact cloud services.
Verify a fresh session names the selected registry project and applies shared instructions before tools.
Keep the native runtime's trust/auth steps explicit in the hand-back when human interaction remains.

## Upstream references

- https://learn.chatgpt.com/docs/agent-configuration/agents-md
- https://learn.chatgpt.com/docs/build-skills
- https://learn.chatgpt.com/docs/hooks
- https://learn.chatgpt.com/docs/extend/mcp?surface=cli
- https://developers.openai.com/codex/config-reference
- https://code.claude.com/docs/en/memory
- https://github.com/openai/codex/blob/main/codex-rs/core/src/agents_md.rs

Verified 2026-09-08 with Codex CLI 0.153.2, including native auth/config readback without inference.
The native adapter and launchers require Python 3.11+ for TOML. On an older hook interpreter they search the Homebrew bin directories and absolute PATH entries, then replace the process with an installed supported Python. Use Python 3.11+ for the adapter tests.

## Fleet Claude login

Simon's words, 2026-12-16: "you are supposed to open those for me and fix the config so i don't need to do it myself".

For a requested fleet login, run `python3 ~/.agents/bin/claude_login.py open --show` in the turn of his request (`--show` moves his view to the first login, so only for a login he asked for). If multiple native addresses are recorded, ask once which listed account Simon wants and rerun with `--account EMAIL`. Tell him the target account before he signs in. Each machine gets a visible Login space with a claude-login tab in the already trusted config checkout or a trusted current or registered Git checkout matching the selected account’s profile. A project requiring launcher-enforced instruction exclusions is ineligible for this bare interactive login. Billing labels without native email addresses use the explicitly recorded work-login choices. Name each tab.

After Simon finishes, run `python3 ~/.agents/bin/claude_login.py verify`. Report the machine/account table, reopen only mismatches, and verify again after his input. The flow closes its own verified login spaces and checks native worker screens. The exact four-option account-mismatch picker permits “Copy to TARGET and continue” when both accounts are Simon's recorded logins in one work boundary. Report moved and unconfirmed workers. Leave other choices and permission prompts to Simon. Each key requires a fresh reported native auth picker, unchanged worker identity and foreground, and fresh verification in the worker’s own work profile. Herdr reads, key delivery and space closure are separate operations. An intervening change can race delivery. Creation receipts identify the space, tab and terminal. Changed spaces remain visible for review. An uncertain copy stays pending until confirmed or its original worker is verified finished. The private receipt retains an ended, unconfirmed outcome for later review. Native account verification uses the JSON default of `claude auth status`. [Claude CLI reference](https://code.claude.com/docs/en/cli-reference)

DO add `--organization <id, name, type or tier>` beside `--account` for `open`, `verify`, `switch` or `profile`
when one address has two known plans. The selector resolves to exactly one organization; an ambiguous address
alone completes nothing. Verification names each machine's address, organization name and type, and keeps
the other plan's spaces open. An organization choice in a running chat belongs to the person: the account-copy
matcher never acts on an organization picker. Login state and optional settings: `references/usage-limits.md`
§ One address, two plans. TEST: `bin/claude_login.test.py`
`test_a_same_address_other_organization_is_never_verified_done` and
`test_an_organization_picker_is_never_an_account_copy_action`.

Herdr CLI calls share `bin/herdr.py`; `machine_allocator.run_hc` retains machine policy and delegates execution to that gateway. Quota resume and session rotation are its first direct callers.

### Worker role context

DO load `skills/sk/skills/work-worker/SKILL.md` through the existing native startup hooks. `agent_setup.worker_page` resolves the worker skill from `contracts/agent_roles.json`; SessionStart covers launcher-marked worker terminals at startup, resume and compaction; in-chat subagents keep their existing context. Both providers receive additional context before the task; the brief and its platform/model inference contain no role page, except a managed Codex start in a checkout with its own Codex hooks: the destination launcher announces and adds the canonical page once to the brief, retaining native hook review and only the generic native worker notice. In that exception the original brief survives resume; restoring it after compaction is not guaranteed. Platform, model and size inference still read only the task text. Native trust, caller system prompts, billing and permission settings retain their existing owners. Only terminal workers started by `worker_launch.py` carry `AGENT_WORKER_LAUNCH_ID` and receive the full role. Other delegated headless calls keep their supervisor ownership notice and the file-operations rule. Both launchers validate this context before native exec; the existing destination executable probe rejects a missing or broken page before dispatch.
