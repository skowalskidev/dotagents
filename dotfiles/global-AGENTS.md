# Shared personal instructions

Read `~/.agents/CLAUDE.md` and every `~/.agents/rules/*.md` before starting work.
These are the canonical personal instructions for every agent host. This file is the global entry
for hosts that do not load `~/.agents/CLAUDE.md` themselves: `bin/agents-link.sh` links it into Codex
(`~/.codex/AGENTS.md`), Copilot CLI (`~/.copilot/copilot-instructions.md`), opencode
(`~/.config/opencode/AGENTS.md`), Gemini CLI (`~/.gemini/GEMINI.md`) and Goose
(`~/.config/goose/AGENTS.md`) when each is installed. Apply the shared rules subject to the host's
higher-priority instructions.
Read the current files again after a config update; do not rely on an earlier session's contents.

Before using or declaring a project connector unavailable, read `~/.agents/rules/connectors.md` and
`~/.agents/references/connectors-setup.md`, then run `python3 ~/.agents/bin/connector_registry.py resolve
<capability> --cwd <workspace>` and try its routes in order.
Resolve the project from its git origin and check its identity/environment before accessing services.
The native launcher selects the manifest and credential home; its startup context names them.
If no startup context appeared, run `python3 ~/.agents/bin/agent_runtime.py context --cwd <workspace>`.
Do not infer an auth failure from a missing tool, or assume a login-shell CLI uses this session's home.

Use `~/.agents/references/skill-stack.md` to route the task and its existing living plan to resume it.
`~/.agents/skills/sk` holds the canonical personal skills; third-party skills sit beside it.
Before reading project instruction Markdown, resolve `python3 ~/.agents/bin/agent_runtime.py policy --cwd <workspace>` and apply `~/.agents/references/project-instructions.md`. Keep project-specific instructions in the project when its policy allows them.

Read `~/.agents/references/agent-hosts.md` when configuring or troubleshooting a host.
Hooks require native trust; written instructions remain applicable when a hook is unavailable.
