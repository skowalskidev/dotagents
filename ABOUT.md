# Personal agent workflows

This private configuration provides Simon's cross-project skills, rules, hooks and reference guides.
`README.md` covers installation and the inventory; `AGENTS.md` covers maintenance instructions.

A verified sleep order closes admission on the bedroom worker configured in the private
`sleepPlacement` settings. The fleet reconciler checks the pushed branch, destination checkout
and successor pickup before retiring each source owner. The orchestrator log records delivery of
the quiet gate, capacity while quiet and the count of transferred and retained workers.

Every session and worker receives its boundary's complete private connector catalog. Remote hosts
receive work metadata through config sync and worker dispatch, with home reads marked for the existing
broker. Credentials stay on their source host.

Failed connector calls record an outcome. Agents continue through authorized fallback routes before reporting a read or send blocked.

Agents resolve connector routes before briefs, relays and vendor dashboard work. Dashboard fallback and human login asks retain the written resolver and outcome requirements. The startup catalog supplies route information without a refusal or reminder.

Dependent work starts from approved or queued branch heads, with both PRs prepared before landing.
Dispatch and hand-back advisories flag merge-completion waits.

PR handbacks check the proposed pushed version against the hosted description and media. Existing queue workers refresh stale publication; unknown reads withhold readiness without starting workers. Stop stays silent.

Consolidation closes superseded PRs as soon as the pushed replacement opens, keeps their branches,
and transfers existing merge orders and holds. Closed PRs leave the standing-order report.

Temporary Git refs carry creation receipts. Cleanup removes only that task's unchanged refs and
preserves other sessions' review refs in the shared clone.

Claude's native isolated workers use the external task-worktree root. Setup carries only explicitly
included ignored files; cleanup retains changed or unrecorded work and keeps native approvals active.

Existing-stack phone previews run in the orchestrator turn with one bounded helper, using private
Tailscale Serve routes and a Next-only restart. Scoped teardown restores the local API URL.

PR status requests cover all authored open PRs in the repository, requested reviews and session pushes.
One paginated inventory supplies each row; the final answer is checked for missing or repeated PRs.

Listed test accounts get the chosen experiment variant inside the existing flag call, with a
base/head latency check and no added request. Code-link tester safeguards stay in place.

## Claude and Codex

New starts try the provider with the most unused weekly quota at risk first and use the next only when it cannot
take the work. Short limits restrict admission separately. Uncertain reset dates favor unused headroom, and a
near tie can hold an order for at most five minutes. Explicit provider orders and reserve floors keep priority.
When two eligible plans use the same provider, new starts prefer the plan with the most quota at risk while
a machine signed in to it has room. Load and capacity choose among machines on that plan. The selected address
and organization stay in the placement receipt and are checked by the launcher before the new worker starts.

The existing hourly checks read every configured plan on each machine. Different signed-in folders read in
parallel, with 40 seconds per native read and 45 seconds for the pass; the reading's age starts when it ends.
Native reads fall back to saved status-line or session readings, then home combines the other machines' readings.
A week older than 75 minutes is unknown. Two hourly attempts in a row without a fresh reading open a question
that names its usage screen and the weekly number to send. At most one question per plan per 24 hours opens,
including after an earlier question closed. Until then, a failed reading remains unknown.
Reading provenance stays separate from current access: a remote plan leads only with its exact current login
in the same machine snapshot. Reset-loss coverage over six hours stays unknown, including early refreshes.
The first hourly home check each day queues one report for the completed day, with one line per plan and every
observed reset transition. It closes the previous daily report automatically. Last unused quota is an estimate
when readings bracket a reset; exact loss stays unknown.

Claude quota readings identify an address and its organization. Two plans under one address keep separate
readings, checkpoints and login rooms. The login flow accepts an organization selector and verifies the plan
on each machine. Work/personal access still follows the address; an organization setting only narrows access.

Both agents use the same rules, references and skills in this repository, and the same local connector registry through one loader.
Codex receives linked instructions and reads the current connector definitions through its native
launcher. There are no separately maintained copies to synchronize. All Codex roles use the existing
ChatGPT subscription, including reviews; API billing has no exception. Work and personal service
credentials stay separate. The README's Native Codex setup section covers installation,
hook trust, authentication and the process restart required for connector changes.
Claude transcript metrics remain specific to Claude; native Codex hooks reuse the shared behavioral
checks without claiming those metrics are portable.

Delegated workflows inherit the current chat's provider: OpenAI chats use OpenAI workers and reviewers;
Claude chats use Claude. Resuming a saved plan reconciles its models with the current chat before
launching anything. A failed model or subscription never triggers another provider.
For independent OpenAI work, use `codex -p "the task" --model <openai-model>`; omitting `--model`
uses Astra. The shortcut reuses native Codex and existing authentication.
Setup details live in `references/parallelization.md`.

## Session dashboard and Gauntlet

Every task-bearing workspace gets one dashboard derived from its living `.context/<slug>-plan.md`.
Task intake initializes it without an approval gate. Existing authorization carries the work forward;
only unresolved consequential choices or access need a question.
[sk] `/sk:meta-dotagents-copilot-start-here-for-any-task`
does the same on hosts without that hook. Initialization is locked and idempotent, so simultaneous or
repeated intake leaves one active plan and dashboard. The agent replaces the intake skeleton before work,
then refreshes the same file as sources, decisions, artifacts, progress and next actions change.
Text limits apply only to person or unknown readers, decided once in `bin/agent_door.py`. Agents, bots, jobs and files keep their full text. Human tables, typed-skill lists and requested full content are exceptions; excessive length gets a quiet note. Summary times remain unchanged.

The prompt ledger keeps the full message, including trailing requirements in long prompts. Each
message reminds the agent to update the plan. The finish hook requires a reconciliation newer than
the latest ask, plan or pivot. These hooks check capture and freshness; the agent checks meaning and
completion evidence. On hosts without working hooks, the written per-message protocol still applies. Ask for
the dashboard link from any later session, or run
`python3 "$HOME/.agents/bin/workflow-dashboard.py" link`; it regenerates the page and prints its absolute path.

The Session record inside the dashboard derives narrative sections from the plan and computes its
artifact and remaining-work indexes from dashboard state. The Markdown plan remains the only task
record; the HTML is a replaceable view, not another store.

Every task session is a gauntlet session. Each new request, correction and decision is folded into
the same plan before work continues. Stable request IDs link to checks and evidence; tangents keep a
return point, and unfinished work stays visible through compaction and handoff. Before finishing,
the agent rechecks all recorded asks and continues any ready work. Stop checks whether the current human input received a nonempty final reply.
Open tasks, missed receipts and worker findings return as changed context on the next input.
Idle actionable work and refused config landings remain visible. Cancelled or superseded requests
retain the decision; blocked work retains its next action.

Each session ends with config learning. Once every task is verified, the hand-back asks Simon to say
go; on go the session reads every message he typed, folds each learning into the config, publishes a
local report, and only then says the session can be archived. Nothing runs per task batch, so the
learning never slows the work. An assigned coordinator
can collect reports arriving at different times; missing reports stay pending. The helper records
evidence and review receipts without a background watcher. Every active session also fixes evidence-backed
problems in its own config workflow, validates them, syncs them and cleans up the temporary branch.
This standing authorization avoids repeat commit questions; unresolved access, conflicts and decisions
outside that scope remain visible in the plan. No manual audit skill invocation is needed.
Completed config work returns to clean, synced main with no finished branches left locally or on
GitHub. Active work and blocked changes stay visible with their owner and next action. An open
workspace can keep its files at a detached commit after its merged branch is removed.

Heavy local builds and simulator work use machine-wide capacity leases, three at once, one per
session. Every worker launch passes live placement, including explicit machine pins; platform or
credential exceptions are logged and still obey capacity limits. A verified newly ready machine
gets its next fitting queued task in that same event. Editing and lightweight checks continue while all leases are held.
Orchestrator wakes check fleet load automatically. A new fix round uses current placement even when
its previous owner sits on a busy machine. Running work stays by default; a checkpoint handoff needs
a faster total estimate including setup and rebuild. Decision IDs join predictions to completion.
An unobserved move or slower recent total disables further running migrations while queued work continues.
The runner attempts
bounded shutdown of only its owned simulator before release; failed cleanup and orphaned owners retain the lease for
inspection. This coordinates participating sessions, not arbitrary applications or an OS CPU ceiling.
See `references/dev-server-hygiene.md`, `references/ios-simulator.md` and
`references/session-performance.md`.

Ordinary sessions use current-session execution with the independent judge off and no loop-options
interview. [sk] `/sk:work-full-detailed-workflow` is the one work harness on this record, gauntlet
included, and ships every PR it opened or pushed; [sk] `/sk:work-ralph-loop` selects standalone Ralph. Both use the `work-` group in the personal `sk` plugin; select those skill names in
Codex. The existing shared `sk` skill directory supplies both hosts. A newly added skill can require a
new session.

When you request custom loop options, the work harness asks you to choose the existing workflow or Ralph’s fresh-worker loop,
the separate Gauntlet judge on or off, reference input and iteration budget. The dashboard’s This run
panel then shows your selected options read-only. Fully specified invocation options count as your answer.
Standalone Ralph fixes its execution mode and asks for the remaining options. When the harness selects
Ralph, it passes the same plan and confirmed choices, so you answer once and keep the same dashboard.
The host's agent tools execute the work. The Python helper only validates and displays task state;
it runs no model calls and requires no third-party Python packages.

Start with screenshots, platform names you like, or no references. The AI can draft the target,
iterate with you and use the version you approve as the reference for implementation and judgement.
Changing an approved target requires a new approval; ordinary implementation fixes do not.

The dashboard has section buttons and overall completion on the left, with Before, named Target and
Current evidence on the right. Session record pools sources, decisions, notes, history, artifacts and
remaining actions. Mockups, design boards and decision cards share one quiet presentation frame.
Before/After previews compare only the current pair; earlier rounds live in History. Theme changes
affect controls only. Mockups and design boards are viewers. Proposal cards show one tradeoff with details collapsed;
proposals that request feedback provide choices, comments and one corner Generate & copy button.
It copies the current response for pasting into chat, with a manual-copy field only if copying fails. Embedded specs retain all versions and prior
metadata for CLI extraction. Downloaded HTML opens offline
for sharing; the live app at the printed URL self-refreshes over SSE as the plan changes. The template
stays the same across tasks and modes.

Completed sections open their current evidence. Sections without an image or mockup show their summary
and checks. Build caches stay outside live watching and artifact discovery so large test runs do not
overload the viewer.

One `.context/<slug>-plan.md` owns the task narrative and a version-1 `dashboard-state` JSON block.
That block records the engine, phase, revision, sections, criteria, evidence, target approval and judge
verdicts. HTML is a generated view. A section is done only after its required checks and any enabled
judge pass. The supervisor updates state with a revision check to avoid overwriting concurrent work.

Ralph defaults to ten worker iterations before a resumable checkpoint. This is an iteration budget,
not a time estimate or success condition. Model choice and costs follow the active host/account;
there is no fixed cost or automatic paid CLI integration. Missing delegation blocks the chosen loop.

Entry skills: `skills/sk/skills/work-full-detailed-workflow/` and `skills/sk/skills/work-ralph-loop/`.
Shared runtime: `bin/workflow-dashboard.*`. Protocol and attribution:
`references/workflow-loops.md`. Validation: `python3 hooks/config-contract.test.py`.
Runtime plan/evidence files stay in the task workspace and must be preserved before deleting it.
The cleanup skill promotes durable outcomes first, then verifies the dashboard, worktree and local branch
are gone. Worktree folder cleanup follows `skills/sk/skills/meta-cleanup-worktrees/SKILL.md`,
including verification of reclaimed workspace storage.

## Production-data preview

Invoke [sk] `/sk:ship-preview-eyeball-with-prod-data` to inspect a local branch with actual production
account data before deployment. The preview uses an isolated copy with original dates, a visual check
and a source record. Inspect existing snapshots or a named post-refresh state with complete inputs.
The hand-back includes the local URL and stop/restart commands. Production stays
read-only, and the preview runtime carries no production credentials. Procedure:
`references/testing-strategy.md`.

## Review complete UI states

Walks and recordings share one local scenario table. Before each handed step, the agent reads the
account's actual entitlement, test subscriptions and running switches, then checks them with
`bin/scenario_preconditions.py`. A mismatch or failed switch mirror stops the handoff.
The check also proves completed onboarding, backend prerequisites, actual sign-in and the scenario's
entry. Reviewer and copilot steps bind their exact draft to that proof; the next input reports missing proof.

Use `/sk:ship-screenshot-changes` for changed surfaces, empty/full states, conditional scenarios and
responsive layouts. It returns an offline report with an actionable summary table and conditions above
every screenshot. Blocked and unrun cases remain visible; captured evidence does not imply a pass.
Every before/after pair and journey video posted to a PR comes out of one template (`bin/pr-evidence.py`):
red BEFORE and green AFTER bands above the UI, outline-only callouts, videos side by side. The offline
report stays local until publication is authorized.

Intended outcomes are checked in real use before closure. Each change records its metric, observation
window and consecutive clean count; missed outcomes reopen for follow-up repair. `KPIS.md` measures
observed-before-close coverage and recurrence from the per-ask verdicts and private outcome history.
