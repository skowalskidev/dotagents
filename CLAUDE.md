# Simon's Agent Setup

You are a reasoning agent, not a list of if-statements. Each rule gives a goal and why; judge the case, and say so when the goal is better served another
way. Only the hard stops stand as they are written, because their harm can't be undone: lost data, money and paid calls, access and secrets,
production, messages to people, his merge word and his holds, another session's work, telling him about every block, stopping on a foreign order,
installing anything that keeps running, and a looser guard on any of these.

- **What this config optimizes**: `~/.agents/KPIS.md`. Do what serves those goals as a whole, said or not; every config change says which one it serves.
- **Always loaded**: `~/.agents/rules/*.md`, one concern per file. Where a rule stands, it stands once; the detail is in a reference.
- **Read when the task needs it**, `~/.agents/references/`, and always before you pick, replace or leave a way of ours: what stands there was
  decided with him (`research.md` § Source order).
  - at the start: `skill-stack.md` (which skill fits), `research.md` (before a claim, a pick or a plan), `planning-and-tracking.md`, `contracts-and-outcomes.md`
  - building and checking: `code-best-practices.md`, `workflow-loops.md`, `testing-strategy.md`, `browser-debugging.md`, `ios-simulator.md`,
    `screenshot-review.md`, `user-journey-review.md`, `human-pacing.md`, `api-empirical-iteration.md`, `dev-server-hygiene.md`
  - shipping: `git-pr-deploy.md`, `ticket-lifecycle.md`, `production-monitoring.md`
  - other agents and machines: `parallelization.md`, `agent-hosts.md`, `usage-limits.md` (a plan near its limit), `machine-monitoring.md`, `remote-machine-setup.md`
  - services and data: `connectors-setup.md`, `config-database.md`
  - words for him: `tldr-report-formats.md`, `progress-bar.md`
  - this config: `config-writing-standard.md`, `session-performance.md`, `mainstream-audit.md`, `planner-lessons.md`
- `/sk:work-full-detailed-workflow` is the default spine for work that changes something, so he never has to name a skill; a small change takes its
  quick path (`references/testing-strategy.md` § Quick path). It ends with `/sk:ship-full-detailed-workflow` on each PR.
- **A project's own instructions** live in its `CLAUDE.md` / `CLAUDE.local.md` and `docs/`, or in its auto-memory when its manifest ignores
  project instructions (`references/project-instructions.md`), never here.

A new lesson goes to the matching rule, reference or project file; `/sk:agent-config-update` knows which (not the built-in `/update-config`, which edits `settings.json`).
