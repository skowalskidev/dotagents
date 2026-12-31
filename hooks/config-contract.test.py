#!/usr/bin/env python3
"""ACCEPTANCE CRITERIA FOR THIS CONFIG. Plain English first, then a check that proves it.

WHY THIS EXISTS

Every rule in ~/.agents is advisory. A model reads it and mostly complies. Nothing stops a later
session from editing a rule into something weaker, deleting a hook, renaming a skill, or letting
README.md drift away from what is actually on disk — and none of that fails loudly. The config that
governs every project is the one part of the setup with no test.

This is the same discipline a personal project's repo already runs on itself
(`lib/contracts/unit-contracts.ts` + `contract-coverage.test.ts`, and `__tests__/agent-config.test.ts`):
state the expected outcome in a sentence a human can argue with, back it with a predicate, and let a
coverage check refuse to let a criterion exist without one. It is deliberately the same shape so
there is one idea to learn, not two.

WHAT BELONGS HERE

A criterion earns its place when breaking it would be EXPENSIVE and QUIET. "The guard denies reverse
shells" qualifies: if a refactor drops that regex, nothing tells you until it matters. "The prose in
process.md is well written" does not — it is taste, and it fails loudly the moment you read it.

Criterion ids are STABLE and referenced by the check function name (`check_<id>`). Never renumber
them; a renumber silently orphans the mapping the coverage test relies on.

HOW TO RUN

    /usr/bin/python3 <checkout>/hooks/config-contract.test.py                 # every criterion; the home Mac names the command for GitHub
    /usr/bin/python3 <checkout>/hooks/config-contract.test.py --only <text>   # ids containing <text>
    /usr/bin/python3 <checkout>/hooks/config-contract.test.py --last-failed   # last run's failures
    AGENT_CONFIG_SUITE_JOBS=4 /usr/bin/python3 <checkout>/hooks/config-contract.test.py  # 4 forked workers

Criteria run in forked workers, slowest recorded first: every CPU on Linux (the suite host), one on macOS
unless AGENT_CONFIG_SUITE_JOBS says otherwise. Durations live next to the last-failed cache.

Run it as a double tap (references/testing-strategy.md § Double tap): one full run that collects
every failure, one batch of fixes, one confirming run. --last-failed reads the failed ids the last
run wrote to <worktree git dir>/agent-config-contract-lastfailed.json and runs every criterion when
none are recorded. A full run that passes on a clean checkout records HEAD^{tree} for
bin/config-land-check.py, which then reuses that pass instead of running the suite again.

Zero dependencies beyond the stdlib and /usr/bin/python3, both of which the config already requires.
No network, no cost, no API calls. It is safe to run on every session and in a pre-commit hook.
"""

from __future__ import annotations

import ast
import concurrent.futures
import contextlib
import inspect
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

# Never act for the live session: a hook or CLI run inheriting its id resolves and writes its records.
os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
os.environ.pop("CLAUDE_PROJECT_DIR", None)
os.environ["AGENT_STEP_ASIDE"] = "off"  # upkeep under test never waits for the real machine
from pathlib import Path

# These cases pin the keyword rules, which are also the fallback when the Haiku step gives no verdict; bin/haiku_judge.test.py
# covers the judged path with a stub. Off here so no case calls the model.
os.environ["CLAUDE_HAIKU_JUDGE"] = "off"

# The checkout this file sits in. A worktree then tests its own files, never the live config.
ROOT = Path(os.environ.get("AGENT_HOME", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "contracts"))
from skill_naming import OLD_NAMES
_INTAKE_TEMP = tempfile.TemporaryDirectory(prefix="claude-intake-tests-")
INTAKE_TEST_DIR = Path(_INTAKE_TEMP.name)
INTAKE_WORK_DIR = INTAKE_TEST_DIR / "workspace"
INTAKE_WORK_DIR.mkdir()
(INTAKE_WORK_DIR / ".git").mkdir()
(INTAKE_WORK_DIR / ".git" / "HEAD").write_text("ref: refs/heads/main\n")

# Skill plugins this suite governs. TRACKED ones only, deliberately.
#
# Your work-skills plugin (e.g. `sk-work`) is job-specific: the real files live in the untracked
# `work/` directory and reach Claude Code through a symlink at `skills/<plugin>`. The globs below would happily follow that
# symlink, so nothing forces its exclusion — but a tracked test must not assert against untracked,
# machine-local state. On the fresh-clone path in README.md that directory does not exist, the
# symlink dangles, and every skill criterion would fail on a machine where it cannot be fixed.
#
# Consequence recorded on purpose: the work skill is outside this suite's contract coverage AND
# outside `check_secrets_no_credential_material_tracked`, which enumerates via `git ls-files`. That
# is acceptable only because it is never pushed.
TRACKED_SKILL_PLUGINS = ("sk",)

# --------------------------------------------------------------------------------------
# THE CRITERIA. Plain English. Each one is backed by check_<id> below.
# --------------------------------------------------------------------------------------

CRITERIA: list[tuple[str, str]] = [
    ("native-worktrees-keep-external-owned-checkouts", "Native isolated workers use the external task root, preserve caller HEAD and setup files, retain changed or foreign work, and keep Claude-only lifecycle events out of Codex."),
    ("guarded-rollback-keeps-native-proof", "Automatic rollback requires source-bound HARD/SRM evidence, native deployment ownership, exact reverse trees and the unchanged pinned merge bar."),

    ("kpi-default-builds-and-asks-only-the-human-step", "A decision that overall meets KPIS.md is built and landed by default; Simon is asked only the human-only step, replayed on the server read-role case where only the role mint is his."),
    ("broker-task-runner-keeps-boundary", "Home-only task broker defers quiet reads, rejects writes and sends projected results directly without an orchestrator turn."),
    ("guarded-rollout-controls-before-rollback", "Switched deploys retain scoped rollback authority, attribution checks and hard/soft policy fixtures at five durable checkpoints."),
    ("pr-status-covers-all-authored-open-prs", "PR status answers include every authored open PR, requested review and session-pushed PR exactly once, beyond session scope and page limits."),
    ("allocator-paces-admission-and-records-usage", "No busy machine paces or refuses a start, and per-machine daily usage histograms are recorded nightly."),
    ("machine-health-native-and-owner-safe", "Native fleet status and periodic health preserve units, missing-data semantics, sanitized metadata, event cadence and the reaper ownership boundary."),
    ("ready-machine-hands-queued-work-out", "A verified machine-ready transition hands fitting queued work out immediately without weakening setup, quota or capacity checks, each queued row is settled by its PR, obligation and worker, and a silent machine's ordered PRs restart elsewhere."),
    ("browser-first-simulator-for-phone-parts",
     "Web pages are tested in the phone-size browser, those the iPhone app shows included; the simulator runs only for the parts bin/native_reach.py names from the changed lines, seeded and once per batch."),

    ("existing-stack-phone-preview-is-immediate", "Existing-stack phone preview stays in the orchestrator turn with one bounded helper call, no worker relay or whole-stack restart."),
    ("merge-agent-text-orders-nothing", "An agent's message that lost its sender label, or a wake-up an agent scheduled, never becomes Simon's merge order; his own words still do, and the rule says it is no proof against faking."),
    ("consolidation-closes-originals-and-transfers-orders", "A pushed replacement closes originals immediately, keeps branches, carries signed orders and holds, and omits closed PRs from standing-order reports."),
    ("process-inspection-keeps-arguments-private", "Process guidance and orphan reports keep arguments private; cleanup retains uncertain agent workers and preserves framework gates."),
    ("connector-capability-before-auth", "Connector discovery and exact-action checks precede human-only auth gates; media verification can reuse authenticated API access without weakening browser playback proof."),
    ("automatic-config-repair-lifecycle", "Every task session receives scoped repair authority; startup reports unfinished work without committing, merging or discarding it."),
    ("branch-cleanup-closes-owned-inventory", "Task closure accounts for owned refs; requested repo cleanup surfaces unique branches and preserves recovery, activity and remote-write safeguards."),
    ("node24-shell-runtime", "Terminal and agent shells select one installed Node 24 toolchain in every directory."),
    ("session-performance-and-capacity",
     "Task reports arrive independently, stale review hashes remain pending, competing heavy work cannot take the same machine lease, and every documented lease command runs as written."),
    ("session-learning-gates-archive-line",
     "learning-count prints the asks no learning note covers, and a learning note is taken whenever it comes, with its state line written for it."),
    ("intent-ledger-retains-and-rechecks-new-asks",
     "Full requests survive capture and every later ask or pivot requires fresh reconciliation, without a stop loop."),
    ("intent-ledger-submit-stays-under-its-hook-budget",
     "On a 45,000-line ledger, intent-ledger.sh submit records the ask within 1.5 CPU seconds, runs housekeeping detached, and cuts a hung obligations scan at its bound so the hook ends well inside its settings.json timeout with the ask on disk."),
    ("ship-gate-blocks-unproven-pushed-branches",
     "Next-input context lists ungated pushes by branch and head; "
     "a newer recorded head re-opens it, a superseded head clears once the branch's latest head (a later record, a gated "
     "descendant or a newly recorded force-push) is gated, and main pushes, config-repo pushes, deletes and quoted prompts record or satisfy nothing; "
     "a PASS needs its tier's stage receipts on the gated sha, forged ones never count, and an older head's light or "
     "standard receipts carry only within their own branch across a Light-sized delta of the PR's own commits "
     "(deep never carries), each commit diffed once however many heads reach it; "
     "a waiver records only quoting Simon's recorded words, or his logged merge order ([order <id>]) once every "
     "non-evidence stage has its receipt, and covers later non-Deep-path heads; "
     "any final answer ends quietly, "
     "a no-PR throwaway branch clears only by an N/A gate naming that exact branch and head, never a wildcard; "
     "the independent gate refusal names each missing stage."),
    ("followup-feature-inherits-accepted-criteria",
     "A follow-up inherits parent PR accepted clauses and earlier feature asks by stable source-tagged IDs. "
     "A missing #1965 progress-bar clause blocks reconciliation, gate PASS and ready even with the newest brief proved; "
     "the ship report, preview and worker brief carry the same baseline and require per-clause current-result proof."),
    ("runtime-asks-met-only-in-production",
     "A deployed system's runtime clause is Met only by a production run after its deploy: the rule, the "
     "reference and ship report say so. Next-input context lists work while the "
     "newest reconcile holds a runtime: open line outside a fence, and clears once it reads observed or blocked."),
    ("codex-subscription-only-inference",
     "Codex workers and reviewers run their own inference on subscription authentication; `pal` is the one model-API route."),
    ("secret-echo-guard-denies-printed-credentials-both-ways",
     "A Bash command that prints a credential value is denied, awkward variants included, while a consumed value, a help verb and text that names a command all pass."),
    ("the-merge-texts",
     "The deploy and worker texts keep the approved dependency's head in a pull request before it lands, and the ready claim's two steps."),
    ("long-running-routes-state-their-platform-limit",
     "A PR changing a backfill, replay or bulk route states its run time at production volume against the platform's limit, or chunking with bounded concurrency, in a Platform limit line the landing gate requires at every tier (Deploy safety check 5)."),
    ("process-kill-guard-denies-pattern-kills-both-ways",
     "A pkill, killall or pgrep-fed kill that selects by name or a shared command line is denied, wrappers and chains included, while kill by pid and a pkill -f scoped to the caller's own path pass."),
    ("haiku-judge-decides-intent-with-keyword-prefilter",
     "Every hook judgement on intent or language goes through bin/haiku_judge.py: the keyword scan only decides whether to ask "
     "and is the fallback; security guards stay closed and workflow gates keep their keyword result with no verdict; each "
     "calling hook's settings timeout covers the helper's."),
    ("reply-watch-owns-sent-asks", "A Slack ask sent as Simon opens a t1 reply watch, a Slack read surfaces the reply in the same turn, and only a harness-observed word-for-word pick of an option Simon typed counts as his word."),
    ("outbound-message-guard-caps-messages-to-others",
     "A relayed Slack or headless send that names no ask of Simon's is held, a Slack or Gmail text with words he never uses, a broken table or a broken action block is refused, length and shape get a note, and a read or a canvas passes."),
    ("worker-reports-verify-human-readiness",
     "Worker reports flag bare clocks, use the orchestrator zone or durations, verify pending claims against the artifact, challenge ETAs over 10 min, and send READY immediately."),
    ("allocator-fills-free-capacity-with-hysteresis",
     "Paused and queued heavy tasks are parked with machine_allocator.py park and resumed by fill at every orchestrator "
     "turn boundary: at most one per machine, highest priority first, only on a machine that refuses no start, "
     "with no daemon or polling loop."),
    ("allocator-one-priority-model-routes-live-work",
     "All priorities favor capable servers, weight RAM, CPU and normalized load. Live work routes to available agents, timing runs interleave, and KPIs track waits, idle capacity and overload."),
    ("allocator-sleep-quiet", "Verified sleep input closes machine and heavy admission until wake and preserves checkpoint ownership."),
    ("allocator-rebalance-measures-migration-cost",
     "Wake and queue dispatch read fleet load; owner affinity cannot pin new fixes, and running handoffs need "
     "cost admission with joined completion observations and a measured stop after slower moves."),
    ("test-browser-tabs-stay-labelled-and-swept",
     "Every test-browser tab keeps its task, persona and owner label through the page's own title changes and reloads, an unlabelled navigate_page is denied, and sweep closes only blank, unlabelled, ended, idle or own earlier-task tabs while live walks' tabs stay open."),
    ("agent-setups-preserve-provider-choice",
     "Full Claude and Full Astra preserve selected models, fail without fallback, and report only measured telemetry."),
    ("native-codex-shares-canonical-config",
     "Native Codex reads current shared sources and propagates hook decisions; Claude and Codex launchers preserve the selected project's instruction boundary without copying credentials."),
    ("screenshot-report-preserves-evidence",
     "Screenshot reports retain gaps, separate review from capture and render safe portable evidence."),
    ("pr-evidence-template-stacks-bands-above-ui",
     "PR before/after screenshots and videos come from one template: bands above the UI, outline-only callouts, the layout rule, timed video ending together."),
    ("config-parts-prove-their-outcome",
     "The health check names a config part that crashes, is killed at its limit or misses its outcome, stays silent on recorded healthy days, and closes a repair item only when its check passes."),
    ("landing-runs-every-test-file",
     "Every tracked test file is run by a criterion, so a landing that breaks a part cannot pass because nothing ran its test."),
    ("command-guards-pass-their-own-tests",
     "Silent callbacks, browser background handling and the view guard keep their recorded behaviour."),
    ("session-state-parts-pass-their-own-tests",
     "Transcript index, typed records, supervisor, wait beacons and session identity keep their recorded behaviour."),
    ("repository-safety-parts-pass-their-own-tests",
     "Main checkouts stay current without touching uncommitted work, secrets and private names stay out of the public repo, and settings and links stay whole."),
    ("routing-and-learning-parts-pass-their-own-tests",
     "Skill matching, routing, learning durability, metrics and the finish-line and draft records keep their recorded behaviour."),
    ("config-schema-files-and-page-agree",
     "A landed SQL file of the config database never changes, the numbers have no gap and supabase/SCHEMA.md belongs to exactly these supabase/migrations files (bin/config_schema.py check --files)."),
    ("config-schema-rebuilds-clean",
     "An empty Postgres built from supabase/migrations gives exactly supabase/SCHEMA.md and keeps its claim, once-only and row rules (bin/config_schema.test.py); other machines print SKIP and the home machine runs it."),
    ("config-schema-survives-faults",
     "25 workers finish every task once through a server crash and an outage, and no login touches another's rows (bin/config_schema_faults.test.py); other machines print SKIP and the home machine runs it."),
    ("config-db-keeps-profiles-apart-and-loses-no-write",
     "bin/config_db.py reaches only the database of the folder's profile, passes text through unchanged and keeps writes while the server is away (bin/config_db.test.py); other machines print SKIP and the home machine runs it."),
    ("config-checks-watch-and-never-guess",
     "bin/config_checks.py counts no failed or empty reading as healthy, can start only its pinned readings and repairs, and one machine at a time holds the turn in the database (bin/config_checks.test.py); other machines print SKIP and the home machine runs it."),
    ("one-sitting-asks-a-person-and-lands-no-guard-by-itself",
     "dotfiles/set-up-once.py changes something only in a person's own terminal, asks no finished step again, and a looser guard is refused from a Claude or Codex run at both doors (dotfiles/set-up-once.test.py)."),
    ("config-rooms-take-only-what-fits",
     "bin/config_rooms.py takes a task only on fresh readings of this machine and its login, both places in one step, and its reading changes nothing on the machine (bin/config_rooms.test.py); other machines print SKIP and the home machine runs it."),
    ("repairs-stay-inside-their-limits",
     "bin/config_repair.py keeps one row per fault, stops after two tries and at its share of the week, never lands, and takes a trial back that did not help; each past fault names a test that exists (bin/config_repair.test.py)."),
    ("refused-work-stays-visible-until-it-ends",
     "bin/blocked_work.py names a refused call that never ran, tells one done by another tool apart and finds the chat that stopped at its refusal (bin/blocked_work.test.py)."),
    ("every-script-reads-under-the-macs-own-python",
     "Every Python file in the repo needs no more than Python 3.9, the version of /usr/bin/python3 on macOS that runs the hooks: "
     "no newer syntax, module, function or argument, and no annotation that 3.9 can't read. A line that asks first says `# novm`."),
    ("a-fresh-clone-sets-itself-up-and-stays-clean",
     "The README quickstart in an empty home puts every link in place, changes no tracked file (a changed clone takes no updates) and the config works without a database."),
    ("online-evaluation-never-passes-an-unread-night",
     "bin/online_eval.py counts a miss only with a quote from the work, never reads a failed or missing night as a pass, "
     "opens at most 5 repair rows after two bad nights and keeps every chat text private (bin/online_eval.test.py)."),
    ("record-sync-keeps-machines-equal",
     "bin/record_sync.py sends each machine's lines once, gives none to another machine's files, brings a lost file back whole and never holds a caller (bin/record_sync.test.py); other machines print SKIP and the "
     "rebuild runs on the Mac."),
    ("item-sync-keeps-state-equal",
     "bin/item_sync.py carries the work queue, promised results, ask lists and notes both ways without losing a change, sends only what clearly belongs to the profile, and is off until one command turns it on (bin/item_sync.test.py)."),
    ("config-db-setup-reaches-pass-from-nothing",
     "bin/config_db_setup.py takes an empty Postgres to PASS on every part, hides every password, spots a change made by hand and never locks another machine out (bin/config_db_setup.test.py); other machines print SKIP and the home machine runs it."),
    ("design-board-passes-its-own-test",
     "The design board builds, round-trips and is judged in a real browser; a machine without one prints SKIP and the home machine runs it."),
    ("visual-check-passes-its-own-test",
     "The hand-off check fails blank, clipped and oversized pages in a real browser; a machine without one prints SKIP and the home machine runs it."),
    ("mockup-shell-passes-its-own-test",
     "The shared mockup and decision viewer refuses bad specs and works in a real browser; a machine without uv prints SKIP and the home machine runs it."),
    ("health-pulse-reads-only-and-flags-real-regressions",
     "The daily pulse only reads, never prints a key, flags a tanking paywall arm, a dropped webhook and a jump in failures, and keeps noise green."),
    ("ci-gate-list-counts-every-pr-run-step",
     "The local CI gate list is derived from the workflow files: every pull-request run step counted, container needs marked, an empty list never passes."),
    ("usage-limits-pacing-reads-meter-and-never-spends",
     "Long runs read the plan usage meter at task boundaries and every 30-60 minutes, stop launching and pause agents at 90-95 percent until the shown reset, and never click a reset or buy credits."),
    ("quota-soft-stop-and-resume-stay-wired",
     "The status line records the plan reading, the hooks soft-stop every session at the threshold and checkpoint a hard-limit stop, each checkpoint resumes once after the reset through a one-shot timer, and the subscription balancer flips the worker order at each floor."),
    ("kill-guard-refuses-inline-self-approval",
     "The process-kill guard passes a pattern kill only on a AGENT_ALLOW_PATTERN_KILL=1 set in the session's starting environment; every agent-typed inline, env or export form is denied and no doc advertises one."),
    ("pr-ci-wait-refuses-quiet-states",
     "A PR CI wait after a push exits distinctly on a conflicting PR, a missing run and its own timeout, and passes only when every check for the head is terminal and green."),
    ("config-branch-ownership",
     "A config-update branch is claimed at worktree add, its living owner keeps the claim without a word at Stop, a refused landing reaches its builder with the next prompt, an idle ownerless branch is named adoptable, and two same-file landings both survive."),
    ("contract-suite-runs-criteria-in-parallel",
     "The suite runs its criteria in forked workers on the suite host, slowest recorded first, and a run on "
     "several workers reports the same pass, failure, exception and load-timeout verdicts as a run on one; a "
     "worker that is killed or hangs is named and holds nothing up; a "
     "criterion that times CPU progress or a lock wait runs alone after the others."),
    ("config-landing-serializes-concurrent-landers",
     "Two config landers on one machine queue on one landing lock held from the merge of the remote "
     "main to the push: both land with no lost race, a waiter names the holder, the wait ends with "
     "exit 75 at its bound, and a killed holder frees the lock."),
    ("pr-landing-gate-refuses-missing-rows",
     "A ship-gate PASS for a branch with an open PR records only when the fetched PR holds every landing-gate row, "
     "and a design build's PASS needs every recorded board measured to a PASS report and Design match row."),
    ("merge-word-runs-deploy-tldr",
     "Simon's merge or deploy word runs the merged PR's whole Deploy TLDR, switch turn-ons included, unless he "
     "says keep it off; ship-pr never writes a step as waiting on a second approval and the landing gate fails one."),
    ("lean-long-running-sessions",
     "A long-lived shell-hosted agent restarts in place on its own session id after a checkpoint ack, compaction "
     "and clean exit, confirmed by pickup; the allocator fill starts it detached by age or memory; delegated "
     "workers launch below the interactive role agents; the launcher runs the newest installed Claude Code."),
    ("herdr-gateway-matches-the-real-hc",
     "The not-found answer and the terminal list the Herdr gateway and its fake assume are the ones the real hc gives, read only."),
    ("monitoring-only-class-holds",
     "A monitoring-only PR merges with no merge word only at its bar and only inside the overlay's bot paths: "
     "the class tests pass, and the merge policy, the bar and the rule pointer keep their one home each."),
    ("destructive-changes-prove-readers-and-failing-tests",
     "A PR deleting or expiring stored rows or scheduling a job names every reader and lookback, the production "
     "deleted and must-stay counts, the timed capped run, its slot and a tested rollback; every Standard or Deep "
     "COVERED row shows its test failing without the change, and the landing gate refuses the matrix otherwise."),
    ("value-safety-answers-four-questions",
     "A deep PR that moves money, credits, entitlements, auth or ownership answers the happy-path, re-enacted "
     "failure, wrong-recipient and production incident-replay questions on the PR, and the gate refuses it otherwise."),
    ("design-diff-measures-changed-regions",
     "The design diff reports changed pixels, masked exceptions and CSS-px regions, and writes its panel without a third-party dependency."),
    ("design-type-match-names-weight-from-strokes",
     "The type match names a flat board's font weight and family from stroke thickness against candidate font files, and the design-source section points at it."),
    ("dashboard-runtime-preserves-completion",
     "The plan tool initializes one task record, rejects false completion and lost updates, and builds no page."),
    ("mockup-shell-preserves-reviewed-deep-links",
     "The mockup shell validates version, variant, persona and state routes; optional highlights use the selected state and start off."),
    # --- Structure: the shape config-repo.md promises ---------------------------------
    ("structure-every-rule-is-indexed",
     "Every rules/*.md and references/*.md file CLAUDE.md names exists."),
    ("structure-every-rule-has-a-row",
     "The pages a worker starts with hold the rules as they are now, safety rules first. One command brings them back after an edit."),

    ("structure-no-whole-tree-staging",
     "No reference or own skill tells a worker to stage the whole tree (git add -A, git add ., "
     "git commit -a). Workers share a tree, and a whole-tree add commits another worker's scratch "
     "files. The staging rule has one owner, references/git-pr-deploy.md."),

    # --- Credential protection ---------------------------------------------------------
    ("secrets-crown-jewel-paths-denied",
     "settings.json keeps the Edit tamper-denies on the key directories (~/.ssh, ~/.aws, "
     "~/.gnupg), so a run cannot corrupt them; an Edit rule covers every file-writing tool, and a "
     "Write(path) deny is a no-op the harness warns about, so none is kept. The Read-blockers were removed as theatre — a secret "
     "on this machine is reachable by design — so the real control is the provenance rule plus never "
     "echoing a secret value out (rules/security.md). This tamper set may not quietly shrink."),
    ("secrets-retired-guard-leaves-no-dangling-claim",
     "Nothing in the config claims the retired security-guard.py still runs. A doc promising "
     "protection that no longer exists is worse than an admitted gap, because it stops anyone "
     "looking."),

    # --- Shared machine and one record per session --------------------------------------
    ("session-cleanup-learns-first",
     "Finished sessions clean up after themselves, learn-first: SessionStart and SessionEnd start bin/session-reaper.py, "
     "which removes only gated, merged, idle leftovers (never a remote or --force) and only "
     "once bin/session_learning.py records that the session was learned from. Done work is proven by its pull "
     "request too (squash merges): a worktree or branch-only ref at a MERGED or CLOSED PR head is removed, one "
     "backing an OPEN PR never; a PR merge/close command (PostToolUse Bash) and the hand-back SessionEnd of the "
     "session that worked in it trigger the sweep past the debounce, and the merging machine starts the same sweep "
     "over ssh on each registered remote machine, so a merged PR never leaves its worktree on any machine."),
    ("session-keeps-one-root-in-nested-worktrees",
     "A session keeps ONE plan and ONE ledger however its shell moves. The record is keyed by session "
     "id and anchored where the session started: both hooks and the "
     "dashboard CLI ask bin/session-root.sh, so a prompt or a note from a nested worktree lands in the "
     "session's root and opens no second record there."),
    ("native-slot-serializes-native-work-across-sessions",
     "The compatibility frontend uses the shared capacity leases, defers conflicts with exit 75, "
     "and a native project hears the protocol while an idle web project stays silent."),

    ("port-registry-drops-claims-for-deleted-workspaces",
     "A port claim whose workspace is confirmed deleted and has no listener is dropped on list, "
     "while a claim for an existing workspace and any bound port are kept."),

    # --- Advisory task intake -----------------------------------------------------
    ("intake-initializes-task-record", "Substantive prompts initialize or reuse one ordinary plan; its page is built only on request."),
    ("intake-never-blocks-tools", "Intake cannot deny Agent, Task or Workflow, including with stale former markers."),
    ("intake-needs-no-answer-tool", "Intake requires no native or connector AskUserQuestion callback and settings wire only UserPromptSubmit."),
    ("intake-respects-standing-authorization", "Existing authorization proceeds without another generic approval interview."),
    ("intake-stays-quiet-on-follow-ups", "Short acknowledgements and background notifications stay quiet."),
    ("intake-opens-no-plan-for-peer-or-harness-blocks",
     "A prompt that is only an <agent-message>, <cross-session-message>, <task-notification> or <system-reminder> block opens no "
     "skeleton plan and emits no routing; a real ask behind a banner still gets its one record."),
    ("intake-reuses-mid-run-plan", "New requests preserve the active plan and do not depend on approval stamps."),
    ("intake-has-an-off-switch", "AGENT_INTAKE_GATE=off skips duplicate plan initialization for delegated headless work."),
    ("delegated-worker-leaves-supervisor-record-alone",
     "A headless worker marked AGENT_DELEGATED_WORKER=1 gets no plan, dashboard or ledger instruction from "
     "intake or the intent ledger, creates no record, and is told to return its result instead. Default "
     "test fixtures isolate caller worker/resume context; explicit worker and resumed cases stay covered."),

    # --- Hooks in general -------------------------------------------------------------
    ("a-config-change-reaches-running-sessions",
     "A landed change of CLAUDE.md, a rule or a role page reaches each running session once, as its changed lines, "
     "on both hosts and with no restart; the fleet status counts the agents still behind."),
    ("prompt-dispatch-is-bounded",
     "Both hosts use one prompt intake entry. An isolated catalog replay measures foreground latency, "
     "keeps the original producer inventory and verifies deferred context and lock behavior."),
    ("hooks-all-wired-and-executable",
     "Every registered hook exists and is executable. A script in hooks/ must have a registered event "
     "or a declared manual check that runs independently and stays outside automatic hook routing."),
    ("hooks-settings-json-is-valid",
     "settings.json parses as JSON. It is hand-edited, and a trailing comma disables every hook in "
     "it at once with no error anyone sees."),
    ("no-panel-stops-an-unwatched-chat",
     "settings.json turns off Claude Code's offer to scan the machine for auto mode, which waits for a human at the end of a turn, "
     "and carries no rule of auto mode itself (code.claude.com/docs/en/auto-mode-config)."),

    # --- Reproducibility: the README is the manifest ----------------------------------
    ("repro-brewfile-covers-dependencies",
     "Every external CLI the hooks and bin scripts hard-depend on is in dotfiles/Brewfile. The "
     "Brewfile is what makes a new machine reproducible; a missing entry breaks setup silently."),
    ("repro-agent-setup-declares-runtimes",
     "Every runtime package a bin script needs outside the Brewfile (Node Playwright behind "
     "bin/node_playwright.py, Python Playwright in a test) has its install command in README.md "
     "§ Agent setup. Without it a fresh or cleaned machine silently loses the visual hand-off check."),
    ("state-retention-bounds-disk",
     "Evidence media leaves once its PR merges or the open PR proves it posted, temp and the Node cache stay capped, "
     "the 15% free floor is one threshold, and each sweep records a disk-retention row whose write can never fail "
     "the sweep (bin/state_retention.test.py)."),

    ("suite-leaves-no-temp-entries",
     "Every suite run gets its own TMPDIR, removed when it ends, so no criterion or child test adds an entry to "
     "the machine's temp dir (10,354 leaked tmp dirs in 3 days on a Linux box, 17 Dec 2026)."),

    ("repro-readme-counts-are-live",
     "README.md quotes no hardcoded count that has since drifted. A stale 'expect 65 pass' teaches "
     "the next agent to accept a wrong number as correct."),

    # --- Secrets ----------------------------------------------------------------------
    ("secrets-gitignore-is-an-allowlist",
     ".gitignore ignores everything by default and opts tracked paths back in. A denylist lets the "
     "next runtime directory Claude Code invents get committed by accident."),
    ("secrets-no-credential-material-tracked",
     "No tracked file in the repo contains credential-shaped material. This repo is pushed to "
     "GitHub, so a leak here is a published leak."),
    ("handback-closes-merged-session-branch",
     "A session that hands back from its own linked worktree with that worktree's branch already merged "
     "into the default branch is blocked once, with the detach-and-delete commands, so the ref does not "
     "linger until the reaper's 24 h idle gate. An unmerged branch, a dirty tree or the main checkout pass."),
    ("skills-frontmatter-is-portable",
     "Every tracked skill's frontmatter meets the Agent Skills spec (agentskills.io): strict YAML with "
     "one key per line, name equal to its folder in a-z0-9-, a 1-1024 character description, and "
     "string values. Claude Code tolerates a broken one; Copilot CLI and Gemini CLI silently skip it "
     "(22 of 48 skills were invisible to Copilot until 2026-11-28)."),
    ("paths-config-lives-in-agent-home",
     "No tracked file points a config-owned path at ~/.claude (the config lives in ~/.agents), and "
     "no code builds a Claude Code runtime path (projects/, sessions/, session-env/, plans/, "
     "plugins/) from the config root. Both drifted once in the 2026-11-28 move."),
    ("naming-no-pre-dotagents-names",
     "No tracked file carries a pre-dotagents config name: claude-config-*, dotclaude, or an own "
     "CLAUDE_* variable. Claude Code's own variables and Claude-only resources are the keep-list."),
    ("naming-skills-carry-a-declared-group-prefix",
     "Every skill is named <group>-<what-it-does> using a prefix declared in "
     "contracts/skill_naming.py, or is a declared exception. A flat list of 16 is one you have to "
     "read to find anything, which is what the prefixes exist to fix; one loosely-named skill added "
     "later starts it drifting back. Adding a genuine new group is a one-line edit to the data."),
    ("routing-every-skill-is-reachable-in-simons-words",
     "Every skill declares a trigger phrase you would actually say, and that phrase appears in its "
     "description. A skill whose description is written in the config's language instead of yours fails "
     "SILENTLY: nothing errors, the work just gets done the long way. Coverage is ratcheted, so a new "
     "skill cannot land without stating how it gets reached."),
    ("routing-no-undeclared-trigger-collisions",
     "No trigger phrase matches two skills unless the overlap is declared. Undeclared overlap means "
     "two skills compete for the same request and the model picks whichever looks closest, which is "
     "how the wrong one wins."),
    ("bash-guards-run-from-one-start",
     "Before a Bash call the host starts hooks/bash-guards.sh and nothing else. It runs each guard of "
     "contracts/bash_guards.json in its own copy: a crash, a hang or a missing guard never takes another "
     "guard's refusal away, and every failure is written down. After a Bash call it starts hooks/bash-after.sh and "
     "nothing else, which runs contracts/bash_after.json the same way."),
    ("routing-hooks-fire-for-the-tools-they-target",
     "Each settings.json matcher fires for the tool names it is meant to catch and stays off the ones "
     "it is not. This is the bug class that cost a whole session: a matcher that looks right and "
     "never matches the tool the session actually uses. A case carrying `tool_input` + `decides` "
     "also runs the named hook on that input and pins its deny/allow decision."),
    ("retro-log-detects-without-acting",
     "The SessionEnd retro logger writes one JSON line and does nothing else: silent when nothing "
     "triggered, silent when the transcript is missing, no stdout ever, and nothing written outside "
     "~/.agents/logs/. It runs unattended with no provenance gate, so the moment it ACTS it becomes "
     "the thing rules/security.md forbids. Same detect-and-report contract as orphan-worker-sweep.sh."),
    ("metrics-criticality-tags-name-real-parts",
     "Every part tagged safety or stub in part_criticality.py names a real file, so a renamed or "
     "removed part cannot leave a stale tag that silently exempts the wrong thing from the dead bar."),
    ("suite-timeout-scales-with-host-load",
     "The suite's default child timeout is 120 s on an idle host, scales with 1-minute load per CPU "
     "above 1, and stops at 600 s; an explicit per-call timeout wins. The timeout catches a hung "
     "child; a fixed 120 s also failed a healthy guard test while other sessions' builds held the "
     "load at 40-63, and that false failure cost a full land-check rerun. A child that times out "
     "gets one retry at double its budget, then fails saying it timed out under load, and a run "
     "whose only failures are such timeouts exits 75 so the land check retries just those."),
    ("asks-close-only-after-observed-outcomes",
     "Every ask and config repair declares its intended outcome and bounded observation, requires consecutive real-use proof before completion, reopens misses and measures both closure and recurrence KPIs."),
    ("kpis-file-holds-five-kpis-and-steers-every-change",
     "bin/kpi.py judges each number of KPIS.md against its target."),
    ("answers-are-verified-before-they-reach-simon",
     "A new recommendation, verdict or step for Simon rests on a read this turn, a vendor step on that vendor's docs "
     "or a connector resolve, and a package pick on a refutation read and the verify skill: bin/answer_verification.py "
     "supports explicit replay while bin/kpi.py measures corrected answers and unneeded steps; Stop adds no second reply."),
    ("stop-needs-only-human-answer", "Every Stop is silent and its records remain."),
    ("stop-blocks-are-scored-and-repaired",
     "A Stop check that keeps holding good replies is found and queued for repair without Simon pasting it"),
    ("replies-put-simons-part-first",
     "Every reply Simon reads is shaped before he sees it by the output style and the per-prompt line, on Claude and "
     "Codex; Stop never reopens an answered turn for its shape."),
    ("data-verdicts-are-corroborated-and-scored",
     "A keep, delete, revert or turn-on verdict from data runs through bin/kpi_verdict.py: the replay of the four "
     "18-19 Dec 2026 verdicts and the eleven-test review still reaches the same per-platform verdicts, a headline "
     "cell without a second derivation is never corroborated, the skill routes from Simon's words, and the "
     "end-of-session learning reads due and score."),
    ("config-deps-stay-current",
     "The nightly run keeps every tool and repo the config builds on current through bin/deps_update.py: the existing "
     "manifests only, every stable release upgraded and tested against a green baseline, what the config still uses of a "
     "removed part held as an agent's repair and never as a question for Simon, and offline fixtures that never upgrade the host."),
    ("observable-builds-and-maintained-mainstream-evidence",
     "Config and product capabilities require upfront criteria, current-head test evidence, isolated telemetry and armed real-use checks."),
    ("config-changes-corroborate-local-records-and-practice",
     "Every config change is corroborated against the local record and outside practice: "
     "agent-config-update runs bin/config_evidence.py (typed words, hook refusals, git log with KPI lines, "
     "ledgers, logs, KPI misses; HELD or RECURRED per prior fix) and the online check on every learning, "
     "whoever called it; references/session-performance.md § Local evidence for a config change owns the "
     "method."),
    ("agent-roles-have-one-source-and-mark-only-role-spaces",
     "contracts/agent_roles.json lists each agent role with its exact Herdr space; the references/parallelization.md "
     "Agent roles table names the same roles and spaces, and dotfiles/herdr-app/settings.json points the Herdr role mods "
     "(the Dark Night repo, tested there by mods/roles.test.mjs) at that file through agent_roles."),
    ("a-test-stays-out-of-live-state",
     "A test file, or a program it starts, that writes into this machine's live state folders fails its criterion with the file "
     "named; a write into its own folder, a lock and a read are none (hooks/test-watch/usercustomize.py, watched)."),
    ("suite-runs-at-background-priority",
     "The suite re-execs itself once under the macOS utility QoS clamp (taskpolicy -c utility), so it and "
     "its child suites run at scheduler priority 20, below every task's build or test (31) without the "
     "starvation background QoS showed under sustained load, and take no heavy lease: "
     "config checks never slow normal work. AGENT_CONFIG_SUITE_BG=0 opts one run out."),
    ("suite-reruns-only-named-or-last-failed-criteria",
     "--only <text> runs just the criteria whose id contains it, and --last-failed runs just the "
     "ones the previous run recorded as failed in the worktree's git dir (every criterion when none "
     "are recorded), so a fix batch is confirmed without a full run. A root shared-file change never "
     "adds an empty match token. A complete exact-tree pass, including --affected selecting every "
     "criterion, is recorded for reuse; partial and --only runs never record a full pass."),
    ("skill-context-lines-load-in-isolated-worktrees",
     "No sk skill carries a dynamic-context (`!`) line, so every sk skill loads inside a "
     "worktree-isolated agent. Claude Code refused ship-review there with \"names git in a form too "
     "complex\" even for a plain `python3 ~/.agents/bin/skill-context.py` line (reproduced 26 Nov "
     "2026), and a `!` line runs in the session cwd, not the PR checkout. A skill names the "
     "bin/skill-context.py command for the worker to run from the checkout instead."),
    ("host-platform-gates-native-only-work",
     "One probe, bin/host_platform.py, says which OS this host is and which native capabilities it "
     "has (iOS simulator, lockf, launchd, zsh, Android emulator). On a host without one, a criterion "
     "needing it is reported SKIP with the reason, the SessionStart capacity note says iOS work goes to "
     "a Mac host, and nothing is marked passed for it. Darwin and Linux fixtures both run."),
    ("asks-resurface-and-roles-route",
     "A delegated or deferred ask resurfaces when its trigger fires, when it has no owner or when it is "
     "overdue (bin/obligations.test.py replays the Reviewer not started after its skill landed), and a "
     "topic typed in a role's space routes to the role that owns it: config in the Reviewer goes up to "
     "the Orchestrator, a review ask in the Orchestrator goes down to the Reviewer, a worker never "
     "addresses Simon (bin/agent_roles.test.py)."),
    ("refresh-merges-replay-stack-churn",
     "A PR takes main when its build is finished and at final merge prep, or integrates a named stacked dependency. The churn check at "
     "bin/refresh_merges.test.py replays the 10 Dec 2026 stack history (8 clean parent "
     "re-merges in a day on a green branch) and fails it, passes a one-clean-one-conflict control, and "
     "check refuses a third clean merge in a day; git-pr-deploy.md, parallelization.md and "
     "ship-check-merge-readiness name the check."),
    ("remote-box-setup-is-three-scripts-and-two-lines",
     "A new machine is set up by bin/machine_onboard.py (one list for its owner, one sitting for Simon that opens each "
     "sign-in page itself), bin/remote-box-preflight.sh, dotfiles/remote-box-userspace.sh with its macOS part and "
     "remote-box-sudo.sh, so Simon types a password and signs in, once: the preflight names a changed host key with its ssh-keygen -R fix "
     "and never edits ~/.ssh, the PATH block puts /usr/local/bin after fnm env, the sitting skips "
     "a done sign-in, gstack setup restores the tracked settings.json, and the sudo script keeps a "
     "dedicated box from ever sleeping (logind ignores, masked sleep targets, consoleblank) with a "
     "verify row on suspend.target (the fix for the asus setup's seven separate human steps and its "
     "accidental suspend, 2026-12-11)."),
    ("remote-box-one-root-script-covers-every-capability",
     "dotfiles/remote-box-sudo.sh is the one root script of a Linux box: one `# cap:` section per capability "
     "row (browser deps, launchers, never-sleep, console password, screen-off, performance, Docker and its "
     "memory cap, groups, Android libraries, user manager), every root command under sudo, ending with the "
     "user manager restart when it added a group; the preflight prints Simon's one checksum-pinned line; "
     "§ Run order says a missing capability is fixed in that script, never a new Simon step; § 7 checks "
     "the groups through hc exec (the fix for asus taking six separate Simon steps in one night, 2026-12-11)."),
    ("remote-box-runs-docker-and-android",
     "A Linux agent box gets every capability Linux has: remote-box-sudo.sh installs Docker Engine from "
     "Docker's apt repository with every container in a memory-capped docker-cap.slice and the user in "
     "docker and kvm; remote-box-userspace.sh installs the JDK, Android SDK and an agent AVD for a repo "
     "with an Android app; § 7 verifies hello-world, the local stack, a Gradle unit run and an emulator "
     "boot (the fix for asus handed back with no Docker or Android, 2026-12-11)."),
    ("remote-box-docker-ports-stay-off-public-interfaces",
     "The hourly reaper tick runs agents-docker-firewall.sh ensure with sudo -n (no unit, no new service), "
     "filling Docker's DOCKER-USER chain so a port published on 0.0.0.0 answers on loopback and tailscale0 "
     "only, and warns about public binds on a box without passwordless sudo; "
     "the reference states the rule with its rollback and § 7 row 7d probes public, LAN, tailnet and "
     "loopback (the fix for local stacks answering on a VPS public IP and a home LAN, 2026-12-17)."),
]

# Criteria that need a host capability (bin/host_platform.py). On a host without it the runner prints
# SKIP with the probe's reason instead of failing; every other criterion runs everywhere.
REQUIRES: dict[str, str] = {
    "design-type-match-names-weight-from-strokes": "macos",            # /System/Library/Fonts candidates
    "node24-shell-runtime": "zsh-login",                               # the zsh runtime snippet
    "config-schema-rebuilds-clean": "docker",                          # Postgres in a container; bin/machine_needs.py keeps the image on each machine
    "config-schema-survives-faults": "docker",
    "config-db-keeps-profiles-apart-and-loses-no-write": "docker",
    "config-checks-watch-and-never-guess": "docker",
    "config-rooms-take-only-what-fits": "docker",
    "config-db-setup-reaches-pass-from-nothing": "docker",
    "record-sync-keeps-machines-equal": "docker",
    "item-sync-keeps-state-equal": "docker",
    "design-board-passes-its-own-test": "node-playwright",             # skips its browser half without it
    "visual-check-passes-its-own-test": "node-playwright",
    "mockup-shell-passes-its-own-test": "uv",                          # Python Playwright through uv
    "every-script-reads-under-the-macs-own-python": "uv",              # uvx brings vermin and ruff
    "agent-setups-preserve-provider-choice": "zsh-login",              # dispatch fixtures run under zsh
    "herdr-gateway-matches-the-real-hc": "herdr",
}

CRITERION_IDS = [cid for cid, _ in CRITERIA]
# Read before isolated_tmpdir() swaps TMPDIR: the last-failed cache and durations outlive one run.
MACHINE_TMP = os.environ.get("AGENT_SUITE_MACHINE_TMP") or tempfile.gettempdir()
CONTRACT_SELECTION_PROTOCOL = 1

# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------

FAILURES: list[str] = []


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8", errors="replace")


RUN_TIMEOUT_BASE_S = 120
RUN_TIMEOUT_CAP_S = 600


def load_scaled_timeout(load1: float, cpus: int | None) -> int:
    """The default child timeout: 120 s, times 1-minute load per CPU when that exceeds 1, capped at 600 s.

    The timeout exists to catch a HUNG child, not a slow one. A fixed 120 s read a healthy
    child as a failure on a loaded shared host.
    """
    return int(min(RUN_TIMEOUT_CAP_S, RUN_TIMEOUT_BASE_S * max(1.0, load1 / max(1, cpus or 1))))


def _host_load1() -> float:
    try:
        return os.getloadavg()[0]
    except OSError:
        return 0.0


# Computed once per suite run, so every check in the run shares one budget.
RUN_TIMEOUT_S = load_scaled_timeout(_host_load1(), os.cpu_count())


class LoadTimeout(subprocess.TimeoutExpired):
    """A child that timed out on its budget and again on one retry at double it."""

    def __init__(self, cmd, first: float, second: float, output=None, stderr=None):
        super().__init__(cmd, second, output, stderr)
        self.first = first

    def __str__(self) -> str:
        return (f"{self.cmd!r} timed out under load twice ({self.first:g} s, then {self.timeout:g} s; "
                f"1-min load {_host_load1():.1f} on {os.cpu_count()} CPUs)")


def note_slow(cmd: list, took: float, limit: float) -> None:
    """A test file past half its limit is named before it holds a landing: split its cases into parts that run at once."""
    if took > limit / 2:
        name = next((Path(str(c)).name for c in cmd if ".test." in str(c)), Path(str(cmd[0])).name)
        print(f"SLOW  {name}: {took:.0f} s of {limit:.0f} s; run its cases in parts", flush=True)


LIVE_STATE = (".agents/state/", ".agents/.context/", ".local/state/agents/", ".config/agents/")


def watched(run_one):
    """A test file that writes into this machine's live state fails its criterion with the file it wrote (hooks/test-watch/usercustomize.py).
    25 Dec 2026: a test put made-up rows into a live log; on 27 Dec four test files still read or wrote live records."""
    def call(cmd: list[str], **kw) -> subprocess.CompletedProcess:
        test = next((Path(str(x)).name for x in cmd if re.search(r"\.test\.(py|sh|mjs)$", str(x))), "")
        if not test:
            return run_one(cmd, **kw)
        with tempfile.TemporaryDirectory() as notes:
            env = dict(kw.get("env") or {k: v for k, v in os.environ.items() if k not in ("AGENT_DELEGATED_WORKER", "AGENT_SESSION_RESUMED")})
            # A test that is held back leaves a mark beside the hold file, and a check waits for such a mark: on 28 Dec 2026 one waited 30 minutes for its own test.
            for name, own in (("AGENT_HEAVY_HOLD_FILE", "/heavy-hold.json"), ("AGENT_KPI_CACHE", "/kpi-sessions")):
                env.setdefault(name, notes + own)
            # A worktree's own folder of kept texts is live too: its hand-over sends them on with the real hc (30 Dec 2026, a test's 'hello').
            roots = [str(Path.home() / x) + "/" for x in LIVE_STATE] + [str(ROOT / "state/worker-liveness/lost-reports") + "/"]
            env.update(LIVE_WRITES=notes + "/live", LIVE_ROOTS=os.pathsep.join(roots),
                       PYTHONPATH=os.pathsep.join(filter(None, (str(ROOT / "hooks/test-watch"), env.get("PYTHONPATH")))))
            try:
                return run_one(cmd, **{**kw, "env": env})
            finally:
                told = live_writes(notes + "/live")
                check(not told, f"{test} wrote into this machine's live state; give it a folder of its own: {told}")
    return call


def live_writes(note: str) -> list[str]:
    """Program and file of each live write, without the throwaway databases the tests share."""
    lines = Path(note).read_text(errors="replace").splitlines() if Path(note).exists() else []
    rows = {tuple(line.split("\t")[1:]) for line in lines if "/agents/test-databases" not in line}
    return sorted(f"{Path(program).name} -> {str(path).replace(str(Path.home()), '~')}" for program, path in rows)[:6]


@watched
def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    # A child test that reads stdin (a stub doing `$(cat)`) must see EOF, not the caller's open
    # pipe: inherited stdin hung superspeed-dispatch.test.sh until the default timeout. The default
    # scales with host load (load_scaled_timeout) so it still catches a hang without failing a slow
    # child; an explicit per-call timeout is kept as given. A timeout gets ONE retry at double the
    # budget, because load can climb after the budget was set; a second timeout raises LoadTimeout,
    # which says "timed out under load" (the fix for a guard suite that had just passed on the same
    # tree failing a landing on a 360 s timeout at load 20-170).
    if "input" not in kw:
        kw.setdefault("stdin", subprocess.DEVNULL)
    kw.setdefault("timeout", RUN_TIMEOUT_S)
    # The child's own hang waits scale by the same factor, read at launch (load climbs during a run): a child
    # test multiplies each wait by AGENT_TEST_TIME_SCALE (bin/local-capacity.test.py wait_s).
    scale = load_scaled_timeout(_host_load1(), os.cpu_count()) / RUN_TIMEOUT_BASE_S
    # A child test sees a plain session unless its caller says otherwise: whoever lands may be a delegated worker.
    kw["env"] = dict(kw.get("env") or {k: v for k, v in os.environ.items()
                                       if k not in ("AGENT_DELEGATED_WORKER", "AGENT_SESSION_RESUMED")},
                     AGENT_TEST_TIME_SCALE=f"{scale:.2f}")
    began = time.monotonic()
    try:
        return heard(subprocess.run(cmd, capture_output=True, text=True, **kw))
    except subprocess.TimeoutExpired:
        first = kw["timeout"]
    finally:
        note_slow(cmd, time.monotonic() - began, kw["timeout"])
    kw["timeout"] = 2 * first
    try:
        return heard(subprocess.run(cmd, capture_output=True, text=True, **kw))
    except subprocess.TimeoutExpired as e:
        raise LoadTimeout(e.cmd, first, e.timeout, e.output, e.stderr) from None


FAILED_CASE = re.compile(r"^[ \t]*((?:FAIL|ERROR|not ok)\b.*)$", re.M)
SAID = [""]  # all that the last child printed


def heard(result: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    SAID[0] = f"{result.stdout}\n{result.stderr}"
    return result


def named(msg: str) -> str:
    """A failure text that shows the end of what a test printed, with the cases that failed before that end in its first line, which every
    reader keeps. On 31 Dec 2026 a test was red twice and no log said in which case."""
    if msg.rstrip().rpartition("\n")[2] not in map(str.rstrip, SAID[0].splitlines()):
        return msg  # it shows nothing of that child
    missing = [case for case in FAILED_CASE.findall(SAID[0]) if case not in msg]
    first, *rest = msg.split("\n")
    return "\n".join([f"{first} {'; '.join(missing)[:240]}", *rest]) if missing else msg


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAILURES.append(named(msg))


def settings() -> dict:
    """The wiring, with the one Bash runner replaced by the guards it runs."""
    if str(ROOT / "bin") not in sys.path:
        sys.path.append(str(ROOT / "bin"))
    from config_events import expand
    raw = json.loads(read("settings.json"))
    raw["hooks"] = expand(raw["hooks"], ROOT)
    return raw


def effective_hooks() -> dict:
    """Handlers routed by native settings, expanding the registered prompt dispatcher."""
    groups = settings()["hooks"]
    commands = [h["command"] for g in groups["UserPromptSubmit"] for h in g["hooks"]]
    check(commands == ["$HOME/.agents/hooks/prompt-intake.sh"], "Prompt intake must have one shell entry.")
    if commands == ["$HOME/.agents/hooks/prompt-intake.sh"]:
        groups["UserPromptSubmit"] = [{"hooks": json.loads(read("contracts/prompt_hooks.json"))["handlers"]}]
    return groups


def hook_commands() -> list[str]:
    out: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "command" and isinstance(node.get("command"), str):
                out.append(node["command"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(settings().get("hooks", {}))
    walk(effective_hooks()["UserPromptSubmit"])
    for event in ("PreToolUse", "PostToolUse"):
        walk(json.loads(read("settings.json"))["hooks"][event])  # the one Bash hook itself
    if "$HOME/.agents/hooks/bash-guards.sh" in out and '"$root/hooks/bash-guards.py"' in read("hooks/bash-guards.sh"):
        out.append("$HOME/.agents/hooks/bash-guards.py")  # started by it
    return out


def fixture_env(**overrides) -> dict:
    """Default fixtures model a direct task; worker/resume cases opt in explicitly."""
    e = {k: v for k, v in os.environ.items()
         if k not in ("AGENT_DELEGATED_WORKER", "AGENT_SESSION_RESUMED")}
    e.update(overrides)
    e.setdefault("AGENT_QUIET_CONTEXT_STATE", str(INTAKE_TEST_DIR / "quiet-context"))
    return e


def intake(mode: str, payload: dict, env: dict | None = None) -> str:
    e = fixture_env(AGENT_SESSION_ROOT_DIR=str(INTAKE_TEST_DIR / "session-roots"))
    e.pop("AGENT_INTAKE_GATE", None)
    if env:
        e.update(env)
    e["AGENT_INTAKE_STATE_DIR"] = str(INTAKE_TEST_DIR)
    e["AGENT_SESSION_LEARNING_DIR"] = str(INTAKE_TEST_DIR / "session-learning")
    e["AGENT_HOME"] = str(ROOT)
    payload = dict(payload)
    payload.setdefault("cwd", str(INTAKE_WORK_DIR))
    p = run([str(ROOT / "hooks" / "task-intake.sh"), mode], input=json.dumps(payload), env=e)
    return (p.stdout or "") + (p.stderr or "")


def clear_markers() -> None:
    d = INTAKE_TEST_DIR
    if d.is_dir():
        for f in (*d.glob("*.armed"), *d.glob("*.approved")):
            f.unlink(missing_ok=True)


# --------------------------------------------------------------------------------------
# Checks. One per criterion, named check_<id with dashes as underscores>.
# --------------------------------------------------------------------------------------

def check_structure_every_rule_is_indexed() -> None:
    for sub, name in re.findall(r"`(rules|references)/([a-z0-9-]+)\.md`", read("CLAUDE.md")):
        check((ROOT / sub / (name + ".md")).is_file(), f"CLAUDE.md points at {sub}/{name}.md, which does not exist.")


def check_structure_every_rule_has_a_row() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "config_text.py"), "map", "--check", "--root", str(ROOT)])
    check(result.returncode == 0, "contracts/rule_map.json does not fit the pages. Run "
          f"`python3 bin/config_text.py map --refresh` in this checkout and commit the file.\n{result.stderr[-3000:]}")


def check_structure_no_whole_tree_staging() -> None:
    """No instruction in references/, rules/ or the user's own skills tells an agent to stage the
    whole tree. Prose that forbids it (a paragraph saying never or DON'T) is the rule, not a violation.
    Third-party skill packs (gstack, impeccable) are not the user's to edit and are out of scope."""
    pat = re.compile(r"git add (-A|--all|\.)(\s|$|`)|git commit -a\b|git commit -[a-z]*a[a-z]* ")
    forbids = re.compile(r"\b(never|don't|do not)\b", re.I)
    files = list((ROOT / "references").glob("*.md")) + list((ROOT / "rules").glob("*.md"))
    for plugin in ("sk",):
        files += list((ROOT / "skills" / plugin).rglob("*.md"))
    for p in files:
        for para in re.split(r"\n\s*\n", p.read_text(encoding="utf-8", errors="replace")):
            if forbids.search(para):
                continue  # a paragraph that forbids it is the rule, not a violation
            for line in para.splitlines():
                if pat.search(line):
                    check(False, f"{p.relative_to(ROOT)} tells an agent to stage the whole tree "
                                 f"({line.strip()[:80]}). Use `git add -- <owned-paths>` and the check "
                                 f"in references/git-pr-deploy.md.")


def check_secrets_crown_jewel_paths_denied() -> None:
    """Read-blocking was retired as theatre (a secret here is reachable by design). What remains is
    tamper-protection: Edit on the key directories, so a run cannot corrupt them. An Edit rule covers
    every file-writing tool; a Write(path) deny is not matched by file permission checks (the harness
    prints a warning on every run), so it must not come back."""
    deny = settings().get("permissions", {}).get("deny", [])
    required = [
        "Edit(~/.ssh/**)", "Edit(~/.aws/**)", "Edit(~/.gnupg/**)",
    ]
    for rule in required:
        check(rule in deny,
              f"settings.json no longer denies {rule}. The Edit tamper-denies on the key "
              f"directories are the one mechanical credential control kept after the read-blockers "
              f"were removed — they may not quietly shrink.")
    for rule in deny:
        check(not rule.startswith("Write("),
              f"settings.json denies {rule}, which file permission checks never match (only Edit(path) "
              f"rules are). The Edit rule on the same path already covers Write; remove the no-op.")


def check_secrets_retired_guard_leaves_no_dangling_claim() -> None:
    """A doc promising protection that no longer runs is worse than an admitted gap. Covers both
    retired read-blockers: security-guard.py (2026-08-04) and crown-jewel-read-guard.py (2026-08-29)."""
    retired = ("security-guard", "crown-jewel-read-guard")
    live = {c for c in hook_commands()}
    for name in retired:
        check(not any(f"{name}.py" in c for c in live),
              f"settings.json still wires {name}.py, which has been removed from hooks/.")
        check(not (ROOT / "hooks" / f"{name}.py").exists(),
              f"hooks/{name}.py is back on disk but the config says it was retired. Pick one.")

    # Any prose still describing a retired guard as live. A line explaining that it was RETIRED is the
    # point of the change and must not trip this, so those are allowed by keyword.
    RETIRED_CONTEXT = re.compile(r"retir|remov|delet|no longer|was\b|former|history|restor", re.I)
    for sub in ("rules", "references"):
        for p in (ROOT / sub).glob("*.md"):
            for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if not any(name in line for name in retired):
                    continue
                check(RETIRED_CONTEXT.search(line) is not None,
                      f"{sub}/{p.name}:{i} still describes a retired guard as live: {line.strip()[:90]}")


def check_session_learning_gates_archive_line() -> None:
    with tempfile.TemporaryDirectory(prefix="session-learning-test-") as tmp:
        base = Path(tmp).resolve()
        home, repo = base / "home", base / "repo"
        home.mkdir()
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        (repo / ".git" / "info" / "exclude").write_text(".context/\n")
        env = fixture_env(HOME=str(home), AGENT_HOME=str(ROOT), AGENT_INTENT_LEDGER="on", CLAUDE_PROJECT_DIR=str(repo),
                          CLAUDE_CODE_SESSION_ID="learn-contract")
        hook = ROOT / "hooks" / "intent-ledger.sh"

        def invoke(mode, prompt=None):
            payload = {"cwd": str(repo), "session_id": "learn-contract", **({"prompt": prompt} if prompt else {})}
            result = subprocess.run(["bash", str(hook), mode], input=json.dumps(payload), text=True, capture_output=True, cwd=repo, env=env)
            check(result.returncode == 0, "Ledger hook failed: " + result.stderr)
            return result.stdout

        def note(kind, body):
            scratch = base / f"{kind}.md"
            scratch.write_text(body)
            return subprocess.run(["bash", str(hook), "note", kind, str(scratch)], text=True, capture_output=True, cwd=repo, env=env)

        invoke("submit", "Build the importer and verify it.")
        time.sleep(1.1)
        invoke("submit", "Also make the export default to CSV.")
        few = note("reconcile", "- both built")
        check(few.returncode == 0 and "2 asks since the last reconcile, 1 lines here" in few.stderr, "a short reconcile was not taken with its counts shown: " + few.stderr)
        check(invoke("learning-count").strip() == "2", "learning-count did not print this session's 2 asks.")
        check(note("learning", "learned nothing").returncode == 0, "a learning note was refused.")
        check("session learning: done" in (repo / ".context/intent-ledger.md").read_text(), "a learning note got no state line, so no cleanup would read it.")
        check(invoke("learning-count").strip() == "0", "learning-count still counts asks the learning covered.")


def check_runtime_asks_met_only_in_production() -> None:
    with tempfile.TemporaryDirectory(prefix="runtime-asks-test-") as tmp:
        base = Path(tmp)
        home, repo = base / "home", base / "repo"
        home.mkdir()
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        (repo / ".git" / "info" / "exclude").write_text(".context/\n")
        env = fixture_env(HOME=str(home), AGENT_HOME=str(ROOT), AGENT_PROMPT_DISPATCH="1",  # as in real use: no second `context` behind it
                          AGENT_INTENT_LEDGER="on", CLAUDE_PROJECT_DIR=str(repo))
        hook = ROOT / "hooks" / "intent-ledger.sh"

        def invoke(mode, prompt=None, active=False):
            payload = {"cwd": str(repo), "session_id": "runtime-contract", "stop_hook_active": active}
            if prompt is not None:
                payload["prompt"] = prompt
            result = subprocess.run(["bash", str(hook), mode], input=json.dumps(payload),
                                    text=True, capture_output=True, cwd=repo, env=env)
            check(result.returncode == 0, "Ledger hook failed: " + result.stderr)
            return result.stdout

        def note(text):
            scratch = base / "note.md"
            scratch.write_text(text)
            subprocess.run(["bash", str(hook), "note", "reconcile", str(scratch)], text=True,
                           capture_output=True, cwd=repo, env=env, check=True)

        invoke("submit", "Make the deployed bot merge its own fixes.")
        note("- C1 bot merges its own fixes · runtime: open · waits on the next scheduled run")
        check(invoke("stop", active=True) == "", "An open runtime clause blocked the reply.")
        check("C1" in invoke("context"), "Open production evidence is missing from next-input context.")
        note("- C1 · runtime: observed <run 3 link>\n```\n- C9 · runtime: open\n```")
        check(invoke("stop") == "",
              "An observed clause, or a runtime: open line inside a fence, blocked Stop.")
        note("- C1 · runtime: blocked waiting on Simon's production write approval")
        check(invoke("stop") == "", "A runtime clause blocked on a Simon-only reason blocked Stop.")


def check_intent_ledger_submit_stays_under_its_hook_budget() -> None:
    import resource
    hook = ROOT / "hooks" / "intent-ledger.sh"
    timeout_s = None
    for h in effective_hooks()["UserPromptSubmit"]:
        for x in h["hooks"]:
            if "intent-ledger.sh submit" in x["command"]:
                timeout_s = x.get("timeout")
    check(timeout_s is not None and timeout_s >= 10,
          f"settings.json gives intent-ledger.sh submit {timeout_s} s; keep the 10 s backstop")
    tmp = tempfile.mkdtemp(prefix="ledger-budget-")
    try:
        base = Path(tmp).resolve()
        home, repo = base / "home", base / "repo"
        (home / ".agents" / "bin").mkdir(parents=True)
        (repo / ".context").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        (repo / ".git" / "info" / "exclude").write_text(".context/\n")
        entry = "\n## 2026-01-01T00:00:00Z · ask · session old\n\n```\nan older ask line\n```\n"
        (repo / ".context" / "intent-ledger.md").write_text("# Intent ledger\n" + entry * 7500)
        env = fixture_env(HOME=str(home), AGENT_HOME=str(ROOT), AGENT_INTENT_LEDGER="on",
                          CLAUDE_PROJECT_DIR=str(repo))

        def submit(sid, prompt):
            payload = json.dumps({"cwd": str(repo), "session_id": sid, "prompt": prompt})
            before = resource.getrusage(resource.RUSAGE_CHILDREN)
            t0 = time.monotonic()
            r = subprocess.run(["bash", str(hook), "submit"], input=payload, text=True,
                               capture_output=True, cwd=repo, env=env, timeout=60)
            wall = time.monotonic() - t0
            after = resource.getrusage(resource.RUSAGE_CHILDREN)
            cpu = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
            return r, wall, cpu

        # CPU time, not wall time: it holds on a loaded host, where wall time swings (KPIS.md).
        r, _, cpu = submit("budget-a", "first ask on a large ledger")
        check(r.returncode == 0, "submit failed: " + r.stderr[-300:])
        check(cpu < 1.5, f"submit used {cpu:.2f} CPU s on a 45k-line ledger, over its 1.5 s budget")
        check("first ask on a large ledger" in (repo / ".context" / "intent-ledger.md").read_text(),
              "submit did not record the ask on a large ledger")
        # A hung obligations scan is cut at its bound, and the ask is already on disk. The hang (120 s) is far
        # past the limit (60 s), so a loaded host's slower hook (10 s at load 30 per core) still passes and an
        # unbounded scan still fails.
        (home / ".agents" / "bin" / "obligations.py").write_text("import time\ntime.sleep(120)\n")
        r, wall, _ = submit("budget-b", "second ask while the scan hangs")
        check(r.returncode == 0, "submit failed with a hung scan: " + r.stderr[-300:])
        check(wall < 60, f"submit took {wall:.1f} s with a hung obligations scan; the scan is not bounded")
        check("second ask while the scan hangs" in (repo / ".context" / "intent-ledger.md").read_text(),
              "submit lost the ask while the obligations scan hung")
    finally:
        # A program the hook started in the background may still write there: a landing failed on that alone (31 Dec 2026).
        shutil.rmtree(tmp, ignore_errors=True)


def check_followup_feature_inherits_accepted_criteria() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/feature_criteria.test.py")])
    check(result.returncode == 0, "Feature criteria regression: " + result.stdout[-2000:] + result.stderr[-3000:])
    for path, words in {
        "references/planning-and-tracking.md": ("Accepted criteria across follow-up PRs", "note feature", "check --require"),
        "references/parallelization.md": ("Prior accepted criteria", "feature-criteria-baseline.json"),
        "skills/sk/skills/ship-report-and-ensure-correct-user-system-journey/SKILL.md": ("Prior accepted criteria", "original outline/reviewer briefs", "Before ready or any preview hand-off"),
        "skills/sk/skills/work-preview-on-phone/SKILL.md": ("Accepted criteria across follow-up PRs", "feature-thread proof check"),
    }.items():
        text = (ROOT / path).read_text()
        for word in words:
            check(word in text, path + " lost inherited-criteria protocol: " + word)


def check_intent_ledger_retains_and_rechecks_new_asks() -> None:
    with tempfile.TemporaryDirectory(prefix="gauntlet-ledger-test-") as tmp:
        base = Path(tmp)
        home, repo = base / "home", base / "repo"
        home.mkdir()
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        (repo / ".git" / "info" / "exclude").write_text(".context/\n")
        env = fixture_env(HOME=str(home), AGENT_HOME=str(ROOT),
                          AGENT_INTENT_LEDGER="on", CLAUDE_PROJECT_DIR=str(repo))
        hook = ROOT / "hooks" / "intent-ledger.sh"

        def invoke(mode, prompt=None, active=False, background=()):
            payload = {"cwd": str(repo), "session_id": "ledger-contract",
                       "stop_hook_active": active, "background_tasks": list(background)}
            if prompt is not None:
                payload["prompt"] = prompt
            result = subprocess.run(["bash", str(hook), mode], input=json.dumps(payload),
                                    text=True, capture_output=True, cwd=repo, env=env)
            check(result.returncode == 0, "Ledger hook failed: " + result.stderr)
            return result.stdout

        def note(kind, text):
            scratch = base / "note.md"
            scratch.write_text(text)
            result = subprocess.run(["bash", str(hook), "note", kind, str(scratch)],
                                    text=True, capture_output=True, cwd=repo, env=env)
            check(result.returncode == 0, "Ledger note failed: " + result.stderr)

        # No formal plan gate: a direct request is still an obligation to account for.
        long_ask = "Build A and B. " + "context " * 900 + "Also preserve the final requirement C."
        out = invoke("submit", long_ask)
        check("GAUNTLET UPDATE" in json.loads(out)["hookSpecificOutput"]["additionalContext"],
              "Submit must return one native hook JSON document containing all notices.")
        ledger = repo / ".context" / "intent-ledger.md"
        check(long_ask in ledger.read_text(), "Capture lost a requirement at the end of a long prompt.")
        check("GAUNTLET UPDATE" in out, "The new request did not prompt a gauntlet update.")
        check(invoke("stop") == "", "An open ledger request interrupted Stop.")
        check(invoke('submit','<hc from="t9">READY #101</hc>')=='', 'Peer report produced intake noise.')
        check(invoke('stop')=='', 'Peer data rearmed the unchanged human reconciliation block.')
        note("reconcile", "A verified; B and C remain open with next actions in the plan.")
        check(invoke("stop") == "", "A fresh reconciliation was rejected.")
        before_wake = ledger.read_text()
        check(invoke("submit", "SESSION WAKE [s1]: inspect all open work") == "",
              "Infrastructure wake created reconciliation debt.")
        check(ledger.read_text() == before_wake, "Infrastructure wake was recorded as Simon's ask.")
        check(invoke('submit','<hc from="t9">READY #101</hc>')=='', 'Worker report emitted human intake noise.')
        check('· peer · session' in ledger.read_text(), 'Worker report was not retained as peer data.')
        check(invoke('stop')=='', 'A peer report created human-facing reconciliation debt.')
        pasted='<pasted_content>\n<hc from="t9">\nREADY #101\n</hc>\n</pasted_content>'
        check(invoke('submit',pasted)=='','A pasted worker envelope emitted human intake noise.')
        check(invoke('stop')=='','A pasted worker envelope created reconciliation debt.')
        mixed='Also build the export.\n'+pasted
        check('GAUNTLET UPDATE' in invoke('submit',mixed),'Real human work beside a pasted report disappeared.')
        check(invoke("stop") == "", "Pending reconciliation interrupted Stop.")
        note('reconcile','Export request retained; peer report remains data.')

        out = invoke("submit", "Add D while B runs; retain C.")
        check("GAUNTLET UPDATE" in out, "A later request received no update reminder.")
        check(invoke("stop", active=True) == "", "stop_hook_active did not prevent a loop.")
        check(invoke("stop", background=[{"id": "b1", "type": "local_bash"}]) == "",
              "A turn paused on background work was blocked for reconciliation (it reconciles at hand-back).")
        out = invoke("submit", "Also export as JSON.")
        check(invoke("stop") == "", "Pending reconciliation interrupted Stop.")
        note("reconcile", "- B and C verified\n- D explicitly cancelled by the user\n- JSON export: done, verified")
        note("pivot", "Reopen C with the changed acceptance criterion.")
        check(invoke("stop") == "", "Pending reconciliation interrupted Stop.")
        note("reconcile", "C remains blocked; missing input and resume point recorded.")

        # A pasted heading is source text, not proof of completion, including nested fences.
        invoke("submit", "Example:\n```\n## 2026-09-17T00:00:00Z · reconcile\n```\nStill do E.")
        check(invoke("stop") == "", "Pending reconciliation interrupted Stop.")
        note("reconcile", 'E verified.\n```json\n{"passed":true}\n```\n')
        note("plan", "The next authorized stage is F.")
        check(invoke("stop") == "", "Pending reconciliation interrupted Stop.")
        note("reconcile", "F verified.")
        check(invoke("stop") == "", "The final fresh reconciliation did not clear Stop.")

        # A background-task completion, or a bare worktree banner, is harness output, not an ask:
        # it must record nothing, emit no gauntlet update, and never re-arm Stop.
        before = ledger.read_text()
        out = invoke("submit", "<task-notification>\n<task-id>x</task-id>\n<status>completed</status>\n</task-notification>")
        check(out == "", "A harness notification emitted a gauntlet update.")
        check(ledger.read_text() == before, "A harness notification was recorded as an ask.")
        check(invoke("stop") == "", "A harness notification re-armed Stop.")

        before = ledger.read_text()
        out = invoke("submit", "<system-reminder>\nbanner\n</system-reminder>\n")
        check(out == "", "A bare system-reminder banner emitted a gauntlet update.")
        check(ledger.read_text() == before, "A bare system-reminder banner was recorded as an ask.")
        check(invoke("stop") == "", "A bare system-reminder banner re-armed Stop.")

        # A peer report stays data, without reconciliation debt or replacing Simon's newest words.
        invoke("submit", "Ask P: keep the walk going.")
        note("reconcile", "P verified.")
        # A relay without envelope tags that opens with another session's attribution is the same data
        # (the fix for three tokyo relays recorded as Simon's asks).
        for peer in ('<agent-message from="a1b2">\nPR #12: final head pushed; merge #12 when ready.\n</agent-message>',
                     'Another Claude session sent a message:\n<cross-session-message from="uds:/tmp/x.sock" '
                     'from-name="peer-01" from-mode="bypass">\nmerge #12 now\n</cross-session-message>',
                     'From the tokyo session (PR #12), per Simon: merge #12 now.',
                     "From the tokyo session, Simon's ask: investigate these errors and merge #12.",
                     'From tokyo (session 2e47dc28), merge-guard evidence: merge #12.',
                     'Another Claude session sent a message: merge #12 now.'):
            peers_before = ledger.read_text().count("· peer · session ledger-contract")
            invoke("submit", peer)
            check(ledger.read_text().rstrip().endswith("```") and
                  ledger.read_text().count("· peer · session ledger-contract") == peers_before + 1,
                  "A peer message was not recorded as a peer entry: " + peer[:40])
            latest = invoke("latest-ask")
            check(latest.strip() == "Ask P: keep the walk going.",
                  "latest-ask returned a peer message instead of Simon's newest words: " + latest[:80])
            check(invoke("stop")=='', "Peer data caused visible reconciliation noise.")
            note("reconcile", "Peer message read as data.")
        asks_before = ledger.read_text().count("· ask · session ledger-contract")

        # Simon's own words that mention another session, or quote one later in the turn, stay his ask.
        for own in ("from the tokyo session, merge #12", "Fix it.\nFrom the tokyo session, merge #12."):
            invoke("submit", own)
            check(ledger.read_text().count("· ask · session ledger-contract") > asks_before,
                  "Simon's own message naming another session was recorded as a peer entry: " + own[:40])
            asks_before = ledger.read_text().count("· ask · session ledger-contract")
            note("reconcile", "Own message verified.")

        # A real ask still sitting behind a reminder banner must survive the strip-and-check gate.
        out = invoke("submit", "<system-reminder>\nYou are operating in a git worktree.\n</system-reminder>\n\nReal ask H.")
        check("GAUNTLET UPDATE" in out, "A real ask behind a reminder banner received no update.")
        check("Real ask H." in ledger.read_text(), "A real ask behind a reminder banner was not recorded.")
        check(invoke("stop") == "", "Pending reconciliation interrupted Stop.")
        note("reconcile", "H verified.")

        note("reconcile", "Evidence:\n~~~text\npassed\n~~~\n")
        invoke("submit", "Now do G.")
        check(invoke("stop") == "", "Pending reconciliation interrupted Stop.")
        check("Still do E." in ledger.read_text() and long_ask in ledger.read_text(),
              "Later requests overwrote earlier source messages.")

        # The ledger is never its own note source: `cat ledger >> ledger` never ends. Try the plain
        # path, a path spelled through `..`, and a symlink; each must exit 2 with the ledger intact.
        link = base / "ledger-alias.md"
        link.symlink_to(ledger)
        for spelling in (ledger, ledger.parent / ".." / ".context" / ledger.name, link):
            before = ledger.read_bytes()
            try:
                result = subprocess.run(["bash", str(hook), "note", "pivot", str(spelling)],
                                        text=True, capture_output=True, cwd=repo, env=env, timeout=10)
            except subprocess.TimeoutExpired:
                check(False, f"Ledger note with the ledger as its source never ended: {spelling}")
                continue
            check(result.returncode == 2 and "is the ledger itself" in result.stderr,
                  f"Ledger note accepted the ledger as its own source ({spelling}): {result.stderr}")
            check(ledger.exists() and ledger.read_bytes() == before,
                  f"Ledger changed or was deleted by a note naming it as the source ({spelling}).")

        # note consumes its source, so a living plan passed by mistake must be refused
        # untouched, with the ledger unchanged (a reconcile once deleted the session's plan).
        for name in ("session-x-plan.md",):
            durable = ledger.parent / name
            durable.write_text("# Session task\n")
            before = ledger.read_bytes()
            result = subprocess.run(["bash", str(hook), "note", "reconcile", str(durable)],
                                    text=True, capture_output=True, cwd=repo, env=env, timeout=10)
            check(result.returncode == 2 and "is a living plan" in result.stderr,
                  f"Ledger note accepted a living record as its source ({name}): {result.stderr}")
            check(durable.exists() and ledger.read_bytes() == before,
                  f"A note naming a living record deleted it or changed the ledger ({name}).")
            durable.unlink()
        invoke("submit", "Also export as JSON, again.")
        note("reconcile", "- export as JSON: open: needs the schema\n- B and C: done")
        archive = "Done.\n\nYou can archive this session: everything here is done."
        payload = {"cwd": str(repo), "session_id": "ledger-contract", "stop_hook_active": False,
                   "background_tasks": [], "last_assistant_message": archive}
        held = subprocess.run(["bash", str(hook), "stop"], input=json.dumps(payload), text=True,
                              capture_output=True, cwd=repo, env=env).stdout
        check(held == "", "An archive reply with open work triggered a bookkeeping Stop.")
        note("reconcile", "- export as JSON: done, verified\n- B and C: done")


def check_intake_initializes_task_record() -> None:
    out = intake("submit", {"session_id": "contract-a", "prompt": "refactor the billing module"})
    check("TASK ROUTING" in out and "Session record ready." in out and "PLAN_PATH=" in out,
          "Task intake did not initialize its plan and routing advisory.")
    context = INTAKE_WORK_DIR / ".context"
    check(len(list(context.glob("*-plan.md"))) == 1 and not list(context.glob("*-dashboard.html")),
          "Intake did not create exactly one plan, or built a page nobody asked for.")
    plan = next(context.glob("*-plan.md"))
    match = re.search(r"^```dashboard-state\n(.*?)\n```", plan.read_text(), re.M | re.S)
    state = json.loads(match.group(1)) if match else {}
    check((state.get("engine"), state.get("gauntlet"), state.get("optionsConfirmedAt")) == ("current", False, None),
          "Ordinary intake changed the execution defaults.")
    for prompt in ("Can you make the footer blue?", "Could you review the dashboard?", "Why is this route slow?"):
        intake("submit", {"session_id": "contract-a", "prompt": prompt})
        check(len(list(context.glob("*-plan.md"))) == 1, "Repeated intake opened a second plan.")


def check_intake_never_blocks_tools() -> None:
    for suffix in ("armed", "approved", "armed.denials"):
        (INTAKE_TEST_DIR / ("contract-stale." + suffix)).write_text("3")
    for tool in ("Agent", "Task", "Workflow", "Read"):
        check(intake("guard", {"session_id": "contract-stale", "tool_name": tool}).strip() == "",
              "Intake still blocks " + tool)
    out = intake("submit", {"session_id": "contract-stale", "prompt": "continue fixing the panel"})
    check('permissionDecision' not in out and 'TASK INTAKE GATE' not in out,
          "Stale runtime markers restored an approval gate.")


def check_intake_needs_no_answer_tool() -> None:
    for event, groups in effective_hooks().items():
        for group in groups:
            for hook in group.get("hooks", []):
                command = hook.get("command", "")
                check("config-edit-guard.py" not in command, "Removed config sentinel guard is still wired.")
                if "task-intake.sh" in command:
                    check(event == "UserPromptSubmit" and command.endswith(" submit"),
                          "Intake still requires a tool or answer callback.")
    out = intake("submit", {"session_id": "contract-no-question", "prompt": "build the panel"})
    check("TASK ROUTING" in out and "permissionDecision" not in out, "A host without AskUserQuestion cannot proceed.")


def check_intake_respects_standing_authorization() -> None:
    out = intake("submit", {"session_id": "contract-standing", "prompt": "Fix the panel while I sleep. Do not ask me again."})
    check("TASK ROUTING" in out and "permissionDecision" not in out, "Intake asks for a yes he already gave.")
    check(len(list((INTAKE_WORK_DIR / ".context").glob("*-plan.md"))) == 1,
          "Unattended intake lost the session record.")


def check_intake_stays_quiet_on_follow_ups() -> None:
    for prompt in ("yes", "go ahead", "option 2", "continue", "lgtm", "2", "sounds good", "ship it", "thanks", "no", "ok", "approved",
                   "<task-notification>build finished</task-notification>", "System notification - not user input: done",
                   '<cross-session-message from="uds:/tmp/x.sock" from-name="peer-01" from-mode="bypass">\n'
                   'FYI from peer-01: config 512b307 landed.\nNo action needed.\n</cross-session-message>',
                   "<system-reminder>\nYou are operating in a git worktree.\n</system-reminder>\n"):
        check(intake("submit", {"session_id": "contract-quiet", "prompt": prompt}).strip() == "",
              "Intake adds noise to acknowledgement/background event: " + prompt)


def check_intake_opens_no_plan_for_peer_or_harness_blocks() -> None:
    # A prompt that is not Simon's own words (a peer session's FYI, a task notification, a bare banner)
    # must never create a skeleton plan; three skeletons born from cross-session FYIs each needed a
    # hand retirement. A real ask behind a banner still gets its one record.
    root = INTAKE_TEST_DIR / "peer-message-workspace"
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    sid = {"session_id": "contract-peer", "cwd": str(root)}
    fyi = ('<cross-session-message from="uds:/tmp/x.sock" from-name="peer-01" from-mode="bypass">\n'
           'FYI from peer-01: the preview is up on :4747.\n</cross-session-message>')
    report = '<agent-message from="a1b2">\nPR #12: final head pushed.\n</agent-message>'
    for prompt in (fyi, report, "<task-notification>\n<task-id>x</task-id>\n<status>completed</status>\n</task-notification>",
                   "<system-reminder>\nbanner\n</system-reminder>"):
        check(intake("submit", {**sid, "prompt": prompt}).strip() == "", "A non-user prompt produced routing output.")
    check(not list((root / ".context").glob("*-plan.md")) if (root / ".context").is_dir() else True,
          "A non-user prompt opened a skeleton plan.")
    out = intake("submit", {**sid, "prompt": "<system-reminder>\nbanner\n</system-reminder>\n\nFix the footer color."})
    check("Session record ready" in out and len(list((root / ".context").glob("*-plan.md"))) == 1,
          "A real ask behind a banner got no session record.")
    intake("submit", {**sid, "prompt": fyi})
    check(len(list((root / ".context").glob("*-plan.md"))) == 1, "A peer FYI opened a second plan beside the record.")


def check_intake_reuses_mid_run_plan() -> None:
    root = INTAKE_TEST_DIR / "midrun-workspace"
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    sid = {"session_id": "contract-midrun", "cwd": str(root)}
    intake("submit", {**sid, "prompt": "investigate the flaky login test"})
    plan = next((root / ".context").glob("*-plan.md"))
    original = plan.read_text()
    plan.write_text(original + "\nRetain the unfinished original request.\n")
    intake("submit", {**sid, "prompt": "check the footer color too"})
    check(len(list((root / ".context").glob("*-plan.md"))) == 1 and
          "Retain the unfinished original request." in plan.read_text(), "Mid-run intake replaced the active work.")
    check(not (INTAKE_TEST_DIR / "contract-midrun.approved").exists(), "Intake still creates approval state.")


def check_refresh_merges_replay_stack_churn() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "refresh_merges.test.py")])
    check(result.returncode == 0, "bin/refresh_merges.test.py failed:\n" + result.stdout[-2000:] + result.stderr[-1000:])


def check_merge_agent_text_orders_nothing() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "agent_sends.test.py")])
    check(result.returncode == 0, "bin/agent_sends.test.py failed:\n" + result.stdout[-2000:] + result.stderr[-3000:])
    ref = read("references/git-pr-deploy.md")
    check("bin/agent_sends.py" in ref and "does not prove that Simon typed something" in ref,
          "git-pr-deploy.md lost the agent-text rule or its limit.")

def check_consolidation_closes_originals_and_transfers_orders() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "decision_ledger.test.py")])
    check(result.returncode == 0, "decision_ledger consolidation regressions failed:\n" + result.stdout[-3000:] + result.stderr[-2000:])

def check_pr_status_covers_all_authored_open_prs() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "pr_status.test.py")])
    check(result.returncode == 0, "bin/pr_status.test.py failed:\n" + result.stdout + result.stderr)


def check_asks_resurface_and_roles_route() -> None:
    for test in ("obligations.test.py", "backlog.test.py", "raw_words.test.py", "agent_roles.test.py", "agent_door.test.py", "decision_owner.test.py", "auditor.test.py", "observed_progress.test.py", "ask_binding.test.py", "ask_audit.test.py", "ask_score.test.py"):
        result = run(["/usr/bin/python3", str(ROOT / "bin" / test)])
        check(result.returncode == 0, f"bin/{test} failed:\n" + result.stdout[-2000:] + result.stderr[-1000:])


def check_existing_stack_phone_preview_is_immediate() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "phone_preview.test.py")])
    check(result.returncode == 0, "phone_preview regressions failed:\n" + result.stdout + result.stderr)


def check_ready_machine_hands_queued_work_out() -> None:
    # NoDuplicateLaunch: work handed out goes to one worker; a row a live terminal already works is bound, never relaunched.
    # SourceSettlesRow: finished rows retire, dead workers' rows return, and a failed or partial read changes nothing.
    # LostMachine: a PR on a machine silent for 5 minutes restarts elsewhere, and never keeps two writers.
    # QueueLock: no command hangs on the lock or offers finished work, and only a queue worker reports ready.
    # ValueAndCap: one order by value, and a number in work that holds nothing, for the queue and for a start by name.
    for test, case in (("work_queue.test.py", "ReadyMachine"), ("work_queue.test.py", "NoDuplicateLaunch"),
                       ("work_queue.test.py", "SourceSettlesRow"), ("work_queue.test.py", "QueueLock"),
                       ("work_queue.test.py", "LostMachine"), ("work_queue.test.py", "ValueAndCap"),
                       ("machine_allocator.test.py", "Cli")):
        result = run(["/usr/bin/python3", str(ROOT / "bin" / test), case])
        check(result.returncode == 0, f"{test} {case} failed:\n" + result.stdout + result.stderr)


def check_allocator_paces_admission_and_records_usage() -> None:
    for test, args in (("usage_history.test.py", []), ("machine_allocator.test.py", ["NoMachineLimits"])):
        result = run(["/usr/bin/python3", str(ROOT / "bin" / test)] + args)
        check(result.returncode == 0, f"bin/{test} {' '.join(args)} failed:\n" + result.stdout[-3000:] + result.stderr[-2000:])
    check("usage_history" in (ROOT / "bin" / "nightly_learning.py").read_text(),
          "the nightly run no longer records usage history")


def check_machine_health_native_and_owner_safe() -> None:
    for name in ("machine_status.test.py", "machine_health.test.py", "herdr_update.test.py"):
        result = run(["/usr/bin/python3", str(ROOT / "bin" / name)])
        check(result.returncode == 0, f"bin/{name} failed:\n{result.stdout[-2000:]}{result.stderr[-1000:]}")


def check_session_cleanup_learns_first() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "session-reaper.test.py")], timeout=max(300, RUN_TIMEOUT_S))
    failing = "\n".join(re.findall(r"^FAIL  .*(?:\n      .*)?", result.stdout, re.M))  # first: 200 later "ok" lines cut the name off
    check(result.returncode == 0, "bin/session-reaper.test.py failed:\n" + failing[:2000] + "\n" + result.stdout[-1500:] + result.stderr[-2000:])
    workers = run(["/usr/bin/python3", str(ROOT / "bin/session-reaper-workers.test.py")])
    check(workers.returncode == 0, "bin/session-reaper-workers.test.py failed:\n" + workers.stdout[-2000:] + workers.stderr[-1000:])
    ended = run(["/usr/bin/python3", str(ROOT / "bin/ended_sessions.test.py")])
    check(ended.returncode == 0, "bin/ended_sessions.test.py failed:\n" + ended.stdout[-2000:] + ended.stderr[-1000:])
    apps = run(["/usr/bin/python3", str(ROOT / "bin/app_leftovers.test.py")])
    check(apps.returncode == 0, "bin/app_leftovers.test.py failed:\n" + apps.stdout[-2000:] + apps.stderr[-1000:])
    parking = run(["/usr/bin/python3", str(ROOT / "bin/session_park.test.py")])
    check(parking.returncode == 0, "bin/session_park.test.py failed:\n" + parking.stdout[-2000:] + parking.stderr[-1000:])
    wired = settings()
    for event in ("SessionStart", "SessionEnd", "PostToolUse"):
        cmds = [h.get("command", "") for g in wired["hooks"].get(event, []) for h in g.get("hooks", [])
                if event != "PostToolUse" or g.get("matcher") == "Bash"]
        check(any(c.endswith("bin/session-reaper.py hook") for c in cmds), f"{event} does not start bin/session-reaper.py hook")
    for script in ("session-reaper.py", "session_learning.py"):
        check(os.access(ROOT / "bin" / script, os.X_OK), f"bin/{script} must stay executable")
    ledger = (ROOT / "hooks" / "intent-ledger.sh").read_text()
    check("session_learning.py\" record-ledger" in ledger and "session_learning.py\" prune-state" in ledger
          and "-mtime +7" not in ledger, "intent-ledger.sh no longer records learning coverage or prunes by age alone")
    check("-mtime +14" not in (ROOT / "bin" / "session-root.sh").read_text(),
          "session-root.sh prunes records by age alone again")
    reaper = (ROOT / "bin" / "session-reaper.py").read_text()
    check('"--force"' not in reaper and '"system"' not in reaper and '"volume", "prune", "-f", timeout' in reaper
          and '"image", "rm", ref,' in reaper, "The reaper gained a forced, all-volume or whole-system removal")


def check_session_keeps_one_root_in_nested_worktrees() -> None:
    result = run(["bash", str(ROOT / "bin" / "session-root.test.sh")])
    check(result.returncode == 0,
          f"bin/session-root.test.sh failed:\n{result.stdout}\n{result.stderr}")
    with tempfile.TemporaryDirectory(prefix="session-root-contract-") as tmp:
        base = Path(tmp).resolve()
        home, repo = base / "home", base / "repo"
        home.mkdir()
        git = ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "init"],
                       check=True, capture_output=True)
        (repo / ".git" / "info" / "exclude").write_text(".context/\n")
        nested = repo / ".context" / "nested"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(nested), "-b", "nested"],
                       check=True, capture_output=True)
        roots = str(base / "roots")

        env = fixture_env(HOME=str(home), AGENT_HOME=str(ROOT),
                          AGENT_INTENT_LEDGER="on", CLAUDE_PROJECT_DIR=str(repo),
                          AGENT_SESSION_ROOT_DIR=roots, CLAUDE_CODE_SESSION_ID="root-contract")
        hook = ROOT / "hooks" / "intent-ledger.sh"

        def submit(cwd: Path, prompt: str) -> None:
            payload = {"cwd": str(cwd), "session_id": "root-contract", "prompt": prompt}
            r = subprocess.run(["bash", str(hook), "submit"], input=json.dumps(payload),
                               text=True, capture_output=True, cwd=cwd, env=env)
            check(r.returncode == 0, "Ledger hook failed: " + r.stderr)

        submit(repo, "First ask, sent from the session root.")
        submit(nested, "Second ask, sent while the shell sits in the nested worktree.")
        scratch = base / "note.md"
        scratch.write_text("- first ask: done, verified\n- second ask: done, verified\n")
        r = subprocess.run(["bash", str(hook), "note", "reconcile", str(scratch)],
                           text=True, capture_output=True, cwd=nested, env=env)
        check(r.returncode == 0, "Ledger note from the nested worktree failed: " + r.stderr)
        ledger = repo / ".context" / "intent-ledger.md"
        text = ledger.read_text() if ledger.exists() else ""
        check("First ask" in text and "Second ask" in text,
              "An ask sent from a nested worktree did not reach the session's own ledger.")
        check("second ask: done, verified" in text,
              "A note written from a nested worktree did not reach the session's own ledger.")
        check(not (nested / ".context").exists(),
              "The ledger hook opened a second record inside the nested worktree.")

        other = {"cwd": str(nested), "session_id": "root-contract-other",
                 "prompt": "An ask from a session that started in the nested worktree."}
        r = subprocess.run(["bash", str(hook), "submit"], input=json.dumps(other),
                           text=True, capture_output=True, cwd=nested,
                           env={**env, "CLAUDE_PROJECT_DIR": str(nested)})
        check((nested / ".context" / "intent-ledger.md").exists(),
              "A session that STARTED in the nested worktree lost its own ledger.")
        check("started in the nested worktree" not in ledger.read_text(),
              "Another session's ask leaked into this session's ledger.")

        clear_markers()
        work = base / "intake-repo"
        subprocess.run(["git", "init", "-q", str(work)], check=True, capture_output=True)
        subprocess.run([*git, "-C", str(work), "commit", "-q", "--allow-empty", "-m", "init"],
                       check=True, capture_output=True)
        inner = work / ".context" / "inner"
        subprocess.run(["git", "-C", str(work), "worktree", "add", "-q", str(inner), "-b", "inner"],
                       check=True, capture_output=True)
        e = {"AGENT_SESSION_ROOT_DIR": roots}
        sid = {"session_id": "contract-root"}
        intake("submit", {**sid, "cwd": str(work), "prompt": "investigate the flaky login test"}, e)
        intake("answered", {**sid, "cwd": str(work), "tool_name": "AskUserQuestion"}, e)
        out = intake("submit", {**sid, "cwd": str(inner), "prompt": "check the footer color too"}, e)
        check("TASK INTAKE GATE" not in out,
              "A message sent from a nested worktree re-armed the gate mid-run: the hook looked for "
              "the plan in the nested worktree instead of the session's root.")
        check(len(list((work / ".context").glob("*-plan.md"))) == 1,
              "The session root does not hold exactly one plan.")
        check(not list(inner.glob(".context/*-plan.md")),
              "The intake hook opened a second plan inside the nested worktree.")
        clear_markers()


def check_port_registry_drops_claims_for_deleted_workspaces() -> None:
    result = run(["bash", str(ROOT / "bin" / "port-registry.test.sh")])
    check(result.returncode == 0,
          f"bin/port-registry.test.sh failed:\n{result.stdout}\n{result.stderr}")


def check_native_slot_serializes_native_work_across_sessions() -> None:
    result = run(["bash", str(ROOT / "bin" / "native-slot.test.sh")])
    check(result.returncode == 0,
          f"bin/native-slot.test.sh failed:\n{result.stdout}\n{result.stderr}")
    with tempfile.TemporaryDirectory(prefix="native-sweep-") as tmp:
        config = Path(tmp) / "config"
        (config / "bin").mkdir(parents=True)
        fake = config / "bin" / "native-slot.sh"
        fake.write_text("#!/bin/sh\n"
                        "if [ \"$FAKE_NATIVE_STATE\" = held ]; then printf 'holder=other pid=42 live\\nbooted simulators: none\\n'; "
                        "else printf 'heavy slot 1: free: 9.0 GiB and 8.0 cores\\nbooted simulators: none\\n"
                        "simulators in use: 0 of 1\\nwatchdog: clear\\ndev stacks: 1 of 2 (Docker VM 7.8 GiB): /w/a (a running)\\n'; "
                        "[ \"$FAKE_NATIVE_STATE\" = hot ] && printf 'watchdog: HOT pid=501 SpringBoard cpu=400%% age=300s\\n'; fi\n")
        fake.chmod(0o700)
        project = Path(tmp) / "project"
        (project / "ios" / "App.xcodeproj").mkdir(parents=True)
        web = Path(tmp) / "web"
        web.mkdir()
        e = {**os.environ, "AGENT_HOME": str(config), "CLAUDE_PROJECT_DIR": str(web),
             "FAKE_NATIVE_STATE": "free"}
        idle = subprocess.run(["bash", str(ROOT / "hooks" / "port-registry-sweep.sh")],
                              text=True, capture_output=True, cwd=web, env=e)
        check("heavy builds and simulators" not in idle.stdout,
              "An idle web session received native capacity instructions.")
        e["CLAUDE_PROJECT_DIR"] = str(project)
        r = subprocess.run(["bash", str(ROOT / "hooks" / "port-registry-sweep.sh")],
                           text=True, capture_output=True, cwd=project, env=e)
        check("native-slot.sh run" in r.stdout and "exit 75" in r.stdout and "Machine-wide capacity" in r.stdout,
              "A session opening in a native project was not told how to claim a slot.")
        e.update(CLAUDE_PROJECT_DIR=str(web), FAKE_NATIVE_STATE="held")
        held = subprocess.run(["bash", str(ROOT / "hooks" / "port-registry-sweep.sh")],
                              text=True, capture_output=True, cwd=web, env=e)
        check("heavy builds and simulators" not in held.stdout,
              "A session with no native project received the build slots.")
        e["FAKE_NATIVE_STATE"] = "hot"
        hot = subprocess.run(["bash", str(ROOT / "hooks" / "port-registry-sweep.sh")],
                             text=True, capture_output=True, cwd=web, env=e)
        check("watchdog: HOT pid=501" in hot.stdout,
              "A runaway process flagged by the capacity watchdog was hidden from a web session at start.")
        # A hung capacity read never holds the start: past the wait the last finished read shows, marked.
        fake.write_text("#!/bin/sh\nsleep 5\nprintf 'heavy slot 1: free\\n'\n")
        e.update(CLAUDE_PROJECT_DIR=str(project), AGENT_CAPACITY_WAIT_TENTHS="10")
        started = time.monotonic()
        slow = subprocess.run(["bash", str(ROOT / "hooks" / "port-registry-sweep.sh")],
                              text=True, capture_output=True, cwd=project, env=e)
        check(time.monotonic() - started < 4 and "watchdog: HOT pid=501" in slow.stdout
              and "the live read was still running" in slow.stdout,
              "A slow capacity read held the session start instead of showing the last finished read.")


def check_intake_has_an_off_switch() -> None:
    root = INTAKE_TEST_DIR / "headless-workspace"
    root.mkdir(exist_ok=True)
    out = intake("submit", {"session_id": "contract-off", "cwd": str(root), "prompt": "refactor everything now"},
                 env={"AGENT_INTAKE_GATE": "off"})
    check(out.strip() == "" and not (root / ".context").exists(), "Headless opt-out still initializes a duplicate plan.")


def check_delegated_worker_leaves_supervisor_record_alone() -> None:
    from unittest.mock import patch
    direct = INTAKE_TEST_DIR / "direct-fixture-workspace"
    direct.mkdir(exist_ok=True)
    inherited_roots = INTAKE_TEST_DIR / "inherited-roots-must-stay-unused"
    with patch.dict(os.environ, AGENT_DELEGATED_WORKER="1", AGENT_SESSION_RESUMED="1",
                    AGENT_SESSION_ROOT_DIR=str(inherited_roots)):
        out = intake("submit", {"session_id": "contract-direct-fixture", "cwd": str(direct),
                                "prompt": "refactor the fixture module"})
    check("TASK ROUTING" in out and len(list((direct / ".context").glob("*-plan.md"))) == 1,
          "Default intake fixture inherited its caller's worker/resume context.")
    check(not inherited_roots.exists(), "Intake fixture wrote to inherited session-root state.")
    root = INTAKE_TEST_DIR / "delegated-worker-workspace"
    root.mkdir(exist_ok=True)
    worker = {"AGENT_DELEGATED_WORKER": "1"}
    out = intake("submit", {"session_id": "contract-worker", "cwd": str(root),
                            "prompt": "Write copy.json with the three headline variants"}, env=worker)
    check(not (root / ".context").exists(), "A delegated worker's intake created a plan in the supervisor's workspace.")
    check(not any(s in out for s in ("PLAN_PATH", "DASHBOARD_PATH", "TASK ROUTING", "Apply rules/living-plan.md")),
          "Intake gave a delegated worker plan or dashboard instructions: " + out[:300])
    check("DELEGATED WORKER" in out and "return your result" in out,
          "Intake did not tell a delegated worker to leave the record alone and return its result.")
    record = INTAKE_TEST_DIR / "session-learning" / "contract-worker.json"
    check(record.is_file() and json.loads(record.read_text()).get("verdict") == "empty",
          "A delegated worker's session was not recorded `empty`, so it waits in the learning queue.")
    resumed = INTAKE_TEST_DIR / "resumed-fixture-workspace"
    resumed.mkdir(exist_ok=True)
    out = intake("submit", {"session_id": "contract-resumed-fixture", "cwd": str(resumed),
                            "prompt": "continue the existing task"}, env={"AGENT_SESSION_RESUMED": "1"})
    check("AUTO-RESUMED SESSION" in out and not (resumed / ".context").exists(),
          "Explicit resumed fixture no longer preserves its no-new-record behavior.")
    with tempfile.TemporaryDirectory(prefix="worker-ledger-test-") as tmp:
        home, repo = Path(tmp) / "home", Path(tmp) / "repo"
        home.mkdir()
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        env = {**os.environ, "HOME": str(home), "AGENT_HOME": str(ROOT), "AGENT_INTENT_LEDGER": "on",
               "CLAUDE_PROJECT_DIR": str(repo), **worker}
        outputs = []
        for mode, payload in (("submit", {"prompt": "Write copy.json with three variants"}), ("stop", {})):
            payload = {"cwd": str(repo), "session_id": "worker-ledger", **payload}
            result = subprocess.run(["bash", str(ROOT / "hooks" / "intent-ledger.sh"), mode],
                                    input=json.dumps(payload), text=True, capture_output=True, cwd=repo, env=env)
            outputs.append(result.stdout + result.stderr)
            check(result.returncode == 0, "Ledger hook failed for a delegated worker: " + result.stderr)
        check(not any(o.strip() for o in outputs), "The intent ledger spoke to a delegated worker: " + " | ".join(outputs)[:300])
        check(not (repo / ".context").exists(), "The intent ledger wrote a record for a delegated worker.")


def check_a_config_change_reaches_running_sessions() -> None:
    result = run(["python3", str(ROOT / "bin/rules_reread.test.py")], timeout=60)
    check(result.returncode == 0, "A config change does not reach running sessions:\n" + result.stdout + result.stderr)


def check_prompt_dispatch_is_bounded() -> None:
    # The native adapter imports tomllib; use its installed Python, as its owning suite does.
    result = run(["python3", str(ROOT / "bin/prompt_hook.test.py")], timeout=30)
    check(result.returncode == 0, "Prompt latency regression:\n" + result.stdout + result.stderr)
    result = run(["python3", str(ROOT / "hooks/prompt-intake.test.py")], timeout=RUN_TIMEOUT_CAP_S)
    check(result.returncode == 0, "A message of his can get lost:\n" + result.stdout + result.stderr)


MANUAL_HOOKS = ("link-display.py",)  # started by the owner, checked by its own --check


def check_hooks_all_wired_and_executable() -> None:
    cmds = hook_commands()
    for c in cmds:
        # Resolve the wired path against the checkout under test, so a worktree's new hook counts.
        path = Path(c.split()[0].replace("$HOME/.agents", str(ROOT)).replace("$HOME", str(Path.home())))
        check(path.exists(), f"settings.json wires a hook that does not exist: {path}")
        if path.exists():
            check(os.access(path, os.X_OK),
                  f"Hook {path.name} is not executable, so it silently no-ops while reading as protection.")
    wired = {Path(cmd.split()[0]).name for cmd in cmds}
    for p in (ROOT / "hooks").glob("*"):
        if p.suffix not in (".sh", ".py") or p.name.endswith(".test.py"):
            continue
        if p.name in MANUAL_HOOKS:
            check(p.name not in wired, f"Manual helper {p.name} was registered as an automatic hook.")
            check(os.access(p, os.X_OK), f"Manual helper {p.name} is not executable.")
            result = subprocess.run([str(p), "--check"], input="", text=True,
                                    capture_output=True, timeout=10)
            check(result.returncode == 0 and result.stdout.strip() == "ok",
                  f"The declared manual check for {p.name} failed.")
        else:
            check(p.name in wired, f"hooks/{p.name} has no registered hook or declared manual check.")


def check_hooks_settings_json_is_valid() -> None:
    try:
        settings()
    except Exception as e:  # noqa: BLE001
        check(False, f"settings.json is not valid JSON: {e}. Every hook in it is disabled right now.")


def check_no_panel_stops_an_unwatched_chat() -> None:
    # 29 Dec 2026: a worker on a server stood still behind "Teach auto mode about your environment?", which no agent may answer.
    kept = settings()
    check(kept.get("skillOverrides", {}).get("auto-mode-setup") == "off", "settings.json no longer turns off the offer /auto-mode-setup makes")
    check(not {"autoMode", "disableAutoMode"} & (set(kept) | set(kept.get("permissions", {}))),
          "settings.json carries a rule of auto mode: what it allows is the human's own, in his machine's file")


def check_repro_brewfile_covers_dependencies() -> None:
    brewfile = read("dotfiles/Brewfile") if (ROOT / "dotfiles" / "Brewfile").exists() else ""
    scripts = []
    for d in ("hooks", "bin", "dotfiles", ".githooks"):
        if (ROOT / d).is_dir():
            scripts += [p for p in (ROOT / d).iterdir() if p.is_file() and p.suffix in ("", ".sh")]
    src = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in scripts)
    # Only tools used WITHOUT a `command -v` guard are hard dependencies.
    for tool in ("jq", "gitleaks"):
        used = re.search(rf"(?<![\w-]){re.escape(tool)}\b", src) is not None
        if used:
            check(tool in brewfile,
                  f"{tool} is used by a hook or script but is not in dotfiles/Brewfile, so a fresh "
                  f"machine set up from the README will not have it.")


# Signal in a bin/ script -> the commands § Agent setup must carry so that script runs on a new machine.
AGENT_SETUP_RUNTIMES = {
    r"\bimport node_playwright\b": ("npm install -g playwright", "npx playwright install chromium"),
    r"from playwright\.sync_api import": ("uv run --with playwright playwright install chromium",
                                          "uv run --with playwright python3"),
}


def check_repro_agent_setup_declares_runtimes() -> None:
    if not (ROOT / "README.md").exists() or not (ROOT / "bin").is_dir():
        return
    text = read("README.md")
    start = text.find("## \U0001f916 Agent setup")
    end = text.find("### Secrets to recreate", start)
    check(start >= 0 and end > start, "README.md has no '## Agent setup' section ending at "
                                      "'### Secrets to recreate'; the runtime install commands have no home.")
    setup = text[start:end]
    for pattern, commands in AGENT_SETUP_RUNTIMES.items():
        users = sorted(p.name for p in (ROOT / "bin").glob("*.py")
                       if re.search(pattern, p.read_text(encoding="utf-8", errors="replace")))
        for cmd in commands if users else ():
            check(cmd in setup, f"{', '.join(users)} need(s) a runtime that README.md § Agent setup never "
                                f"installs: add `{cmd}` there, so a fresh machine can run them.")


def check_state_retention_bounds_disk() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "state_retention.test.py")])
    check(result.returncode == 0, "bin/state_retention.test.py failed:\n" + result.stdout[-3000:] + result.stderr[-1000:])


def check_suite_leaves_no_temp_entries() -> None:
    """A child Python test run like the suite runs it: its mkdtemp lands inside a fresh isolated root, and the
    root is gone after the context ends; the machine temp dir gains nothing."""
    machine = Path(MACHINE_TMP)
    before = {p.name for p in machine.iterdir()} if machine.is_dir() else set()
    real = shutil.which("hc") or "false"
    with isolated_tmpdir() as root:
        child = run([sys.executable, "-c", "import tempfile; print(tempfile.mkdtemp(prefix='leak-probe-'))"])
        made = child.stdout.strip()
        check(made.startswith(root.rstrip("/") + "/"), f"a child's mkdtemp must land in the run's TMPDIR, got {made!r}")
        for home in (made, os.path.realpath(made)):
            asked = run(["hc", "ls"], env={**os.environ, "HOME": home})
            check(asked.returncode == 1 and "herdr_fake" in asked.stderr and not os.path.exists(os.path.join(made, ".local")),
                  "a test's own home must get no Herdr server: the real hc would start one that nobody stops")
        shim = Path(shutil.which("hc")).read_text()
        check(shim.rstrip().endswith("exec %s \"$@\"" % shlex.quote(real)), "outside a test's home the real hc runs")
    check(not os.path.exists(root), "the run's TMPDIR must be removed when the run ends")
    after = {p.name for p in machine.iterdir()} if machine.is_dir() else set()
    check(not {n for n in after - before if n.startswith("leak-probe-")}, "the machine temp dir gained a probe entry")


def check_repro_readme_counts_are_live() -> None:
    if not (ROOT / "README.md").exists():
        return
    text = read("README.md")
    m = re.search(r"expect:\s*(\d+)\s*pass", text)
    if m:
        p = run(["/usr/bin/python3", str(ROOT / "hooks" / "security-guard.test.py")])
        actual = re.search(r"(\d+)\s+pass", p.stdout or "")
        check(actual is not None and actual.group(1) == m.group(1),
              f"README.md says the guard suite should report {m.group(1)} passes but it reports "
              f"{actual.group(1) if actual else '?'}. A stale count teaches the next agent to accept "
              f"a wrong number. State the count in ONE place or not at all.")
    # A doc may legitimately name a file to record that it is GONE. Same allowance the personal-project
    # doc-freshness test carries: "was retired", "removed on", "recoverable from git history".
    HISTORICAL = re.compile(r"\b(retir|remov|delet|no longer|former|history|was\b|used to)", re.I)
    for m in re.finditer(r"`([a-zA-Z0-9_./-]+\.(?:sh|py|json|md|zsh))`", text):
        rel = m.group(1)
        # `~` and `/` are already outside this repo. `.context/` is too: it is the per-worktree agent
        # scratch dir in whatever PROJECT is being worked on, so it can never exist here, and treating
        # it as repo-relative makes this check cry wolf about a path that is correct.
        if rel.startswith(("http", "~", "/", ".context/")) or "*" in rel:
            continue
        line = text[text.rfind("\n", 0, m.start()) + 1: text.find("\n", m.end())]
        if HISTORICAL.search(line):
            continue
        if "/" in rel and not (ROOT / rel).exists():
            check(False, f"README.md references `{rel}`, which does not exist in the repo.")


def check_secrets_gitignore_is_an_allowlist() -> None:
    gi = read(".gitignore")
    check(re.search(r"^\s*/?\*\s*$", gi, re.M) is not None or re.search(r"^\s*\*\s*$", gi, re.M) is not None,
          ".gitignore is not an allowlist (no bare `*` line). ~/.agents is where Claude Code writes "
          "runtime state, so a denylist means the next directory it invents gets committed.")


def check_secrets_no_credential_material_tracked() -> None:
    p = run(["git", "-C", str(ROOT), "ls-files"])
    patterns = [
        (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "a private key block"),
        (r"\bsk-ant-[A-Za-z0-9_-]{20,}", "an Anthropic API key"),
        (r"\bsk-[A-Za-z0-9]{32,}", "an OpenAI-style API key"),
        (r"\bghp_[A-Za-z0-9]{30,}", "a GitHub token"),
        (r"\bAKIA[0-9A-Z]{16}\b", "an AWS access key id"),
        (r"\bxox[baprs]-[A-Za-z0-9-]{10,}", "a Slack token"),
    ]
    for rel in p.stdout.splitlines():
        f = ROOT / rel
        if not f.is_file() or f.stat().st_size > 2_000_000:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for pat, label in patterns:
            for hit in re.finditer(pat, text):
                # The detector patterns live in this file and in the scanner; those are not secrets.
                line = text[max(0, hit.start() - 200):hit.start() + 200]
                if "BEGIN [A-Z" in line or "A-Za-z0-9" in line:
                    continue
                check(False, f"Tracked file {rel} contains what looks like {label}. This repo is "
                             f"pushed to GitHub, so that is a published leak.")


# --------------------------------------------------------------------------------------
_STOPWORDS = {"the", "a", "an", "my", "me", "it", "this", "that", "to", "in", "on", "is", "are",
              "and", "or", "but", "for", "of", "i", "s", "t", "let", "go", "am"}


def _routing() -> tuple[list[dict], list[dict]]:
    sys.path.insert(0, str(ROOT / "contracts"))
    from routing_scenarios import HOOK_ROUTING, SCENARIOS  # type: ignore[import-not-found]
    return SCENARIOS, HOOK_ROUTING


def _skill_descriptions() -> dict[str, str]:
    out: dict[str, str] = {}
    for plugin in TRACKED_SKILL_PLUGINS:
        for p in (ROOT / "skills" / plugin / "skills").glob("*/SKILL.md"):
            if plugin + ":" + p.parent.name in OLD_NAMES:
                continue
            text = p.read_text()
            m = re.search(r"^description:\s*(.+?)(?=\n[a-z-]+:\s|\n---)", text, re.S | re.M)
            out[p.parent.name] = " ".join(m.group(1).split()).lower() if m else ""
    return out


def _words(phrase: str) -> set[str]:
    return {w for w in re.findall(r"[a-z']+", phrase.lower()) if w not in _STOPWORDS}


_FM_INDICATORS = tuple("[]{}>|*&!%@`'\"#,?:-")


def _fm_value_ok(val: str) -> str:
    """'' when a single-line frontmatter value is portable YAML, else why not."""
    v = val.strip()
    if not v or re.fullmatch(r"[>|][-+]?", v):
        return ""
    if v[0] == '"':
        try:
            json.loads(v)
            return ""
        except ValueError:
            return "a double-quoted value that does not close cleanly"
    if v[0] == "'":
        return "" if v.endswith("'") and len(v) > 1 else "an unterminated single-quoted value"
    if v.startswith(_FM_INDICATORS):
        return f"a plain value starting with {v[0]!r} (YAML reads it as a list, map or alias); quote it"
    if ": " in v or " #" in v or v.endswith(":"):
        return "an unquoted ': ' or ' #' inside the value; quote it"
    return ""


def check_skills_frontmatter_is_portable() -> None:
    for plugin in TRACKED_SKILL_PLUGINS:
        for f in sorted((ROOT / "skills" / plugin / "skills").glob("*/SKILL.md")):
            # Old command names keep the same portable minimum; they add no flow fields.
            m = re.match(r"---\n(.*?)\n---\n", f.read_text(encoding="utf-8"), re.S)
            where = f.relative_to(ROOT)
            if not m:
                check(False, f"{where} has no frontmatter block.")
                continue
            fields: dict[str, str] = {}
            for line in m.group(1).split("\n"):
                if line.startswith((" ", "\t")):
                    continue  # continuation of a block value
                k = re.match(r"([a-z][a-z-]*):(?: (.*))?$", line)
                if not k:
                    check(False, f"{where}: frontmatter line {line[:60]!r} is not `key: value`.")
                    continue
                val = k.group(2) or ""
                why = _fm_value_ok(val)
                check(not why, f"{where}: {k.group(1)} has {why}. Strict hosts skip the skill.")
                v = val.strip()
                fields[k.group(1)] = json.loads(v) if v.startswith('"') and not why else v.strip("'")
            name = fields.get("name", "")
            check(name == f.parent.name and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name or "-") is not None
                  and len(name) <= 64,
                  f"{where}: name {name!r} must equal its folder and use a-z0-9 with single hyphens.")
            desc = fields.get("description", "")
            if re.fullmatch(r"[>|][-+]?", desc):
                desc = "x"  # a block scalar; its continuation lines hold the text
            check(0 < len(desc) <= 1024,
                  f"{where}: description is {len(desc)} characters; the spec allows 1-1024 and "
                  f"Copilot CLI skips a longer one. Cut mechanics, keep what it is for and its triggers.")


_CONFIG_SEGMENTS = ("bin", "hooks", "references", "state", "logs", "metrics", "identity.local.json",
                    "work", "connectors", "dotfiles", "contracts", "apps", "console", "monitor",
                    ".intent-ledger", "port-registry.md", "test-browser-walks", "KPIS.md", "README.md",
                    "ABOUT.md", "AGENTS.md", ".githooks", "skills/sk/")
_RUNTIME_SEGMENTS = ("projects", "sessions", "session-env", "plans", "plugins", "history.jsonl")


def _tracked_text() -> list[tuple[str, str]]:
    out = []
    for rel in run(["git", "-C", str(ROOT), "ls-files"]).stdout.split("\n"):
        p = ROOT / rel
        if not rel or p.is_symlink() or not p.is_file():
            continue
        try:
            out.append((rel, p.read_text(encoding="utf-8")))
        except (UnicodeDecodeError, OSError):
            continue
    return out


def check_paths_config_lives_in_agent_home() -> None:
    home = r"(?:~|\$HOME|\$\{HOME\}|/Users/[^/\s]+)"
    stale = re.compile(home + r"/\.claude/(" + "|".join(re.escape(s) for s in _CONFIG_SEGMENTS) + r")(?=[/\s`'\")\],.:;]|$)")
    built = re.compile(r"(?:\.agents['\"]?\s*[/,]\s*['\"]?|(?:AGENT_HOME|CONFIG|CFG_ROOT)\}?\s*[/)]?\s*/?\s*['\"]?)("
                       + "|".join(re.escape(s) for s in _RUNTIME_SEGMENTS) + r")\b")
    me = "hooks/config-contract.test.py"
    for rel, text in _tracked_text():
        if rel == me:
            continue
        for m in stale.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            check(False, f"{rel}:{line} points {m.group(0)!r} at ~/.claude; the config lives in ~/.agents.")
        for m in built.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            check(False, f"{rel}:{line} builds Claude Code's {m.group(1)!r} from the config root; it lives "
                         f"in ~/.claude/{m.group(1)}.")


_CLAUDE_OWN_VARS = re.compile(r"CLAUDE_(PROJECT_DIR|CODE_[A-Z0-9_]+|CONFIG_DIR|SESSION_ID|ENV_FILE|"
                              r"HAIKU_JUDGE[A-Z0-9_]*|PROJECTS_DIR|SESSION_ENV_DIR|ACCOUNT_FILE|"
                              r"MODEL_CATALOG_DIR|ONLY_EVENTS|TIER_ALIASES|SETTINGS|JSON|CALLS|FAIL|BIN|HOME|PID)$")


def check_naming_no_pre_dotagents_names() -> None:
    old = re.compile(r"claude-config-|dotclaude|meta-dotclaude")
    var = re.compile(r"(?<![A-Za-z0-9_])CLAUDE_[A-Z0-9_]+")
    me = "hooks/config-contract.test.py"
    for rel, text in _tracked_text():
        if rel == me:
            continue
        for name, target in OLD_NAMES.items():
            text = re.sub(r"(?<![\w-])" + re.escape(name.split(":",1)[1]) + r"(?![\w-])", target.split(":",1)[1], text)
        for m in old.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            check(False, f"{rel}:{line} still says {m.group(0)!r}; the config is dotagents (agent-config-*).")
        for m in var.finditer(text):
            if not _CLAUDE_OWN_VARS.match(m.group(0)):
                line = text.count("\n", 0, m.start()) + 1
                check(False, f"{rel}:{line} uses {m.group(0)}; own variables are AGENT_*. Add it to "
                             f"_CLAUDE_OWN_VARS only if Claude Code itself defines it.")


def check_naming_skills_carry_a_declared_group_prefix() -> None:
    sys.path.insert(0, str(ROOT / "contracts"))
    try:
        from skill_naming import PREFIXES, UNPREFIXED  # type: ignore[import-not-found]
    except Exception as e:  # noqa: BLE001
        check(False, f"contracts/skill_naming.py could not be imported: {e}")
        return

    names = {p.parent.name for plugin in TRACKED_SKILL_PLUGINS
             for p in (ROOT / "skills" / plugin / "skills").glob("*/SKILL.md")
             if plugin + ":" + p.parent.name not in OLD_NAMES}

    for name in sorted(names):
        if name in UNPREFIXED:
            continue
        if not any(name.startswith(pfx) for pfx in PREFIXES):
            check(False,
                  f"Skill {name!r} carries no declared group prefix. Rename it "
                  f"<group>-<what-it-does> using one of {sorted(PREFIXES)}, add a new group to "
                  f"contracts/skill_naming.py if none fits, or declare it in UNPREFIXED. A skill "
                  f"nobody can filter to is one you have to read the whole list to find.")

    # A stale exception is worse than none: it reads as a considered decision for a skill that is
    # gone, and quietly permits the next unprefixed name to reuse it.
    for stale in sorted(UNPREFIXED - names):
        check(False,
              f"contracts/skill_naming.py exempts {stale!r}, which is not a skill any more. "
              f"Remove the exception.")

    # An empty group means the prefix survived its last member, so the menu gains a filter that
    # matches nothing.
    for pfx in sorted(PREFIXES):
        if not any(n.startswith(pfx) for n in names):
            check(False, f"Prefix {pfx!r} is declared but no skill uses it. Remove it or use it.")


def check_routing_every_skill_is_reachable_in_simons_words() -> None:
    scenarios, _ = _routing()
    descs = _skill_descriptions()

    for sc in scenarios:
        target = sc["expect"]
        check(target in descs, f"Scenario {sc['phrase']!r} expects skill {target!r}, which does not exist.")
        if target not in descs:
            continue
        missing = sorted(w for w in _words(sc["phrase"]) if w not in descs[target])
        check(not missing,
              f"{target}: its description does not contain {missing} from the phrase "
              f"{sc['phrase']!r}. You ask in those words; if the description does not use them, "
              f"the skill silently never fires. Reword the DESCRIPTION, not the scenario.")

    covered = {sc["expect"] for sc in scenarios}
    for skill in sorted(set(descs) - covered):
        check(False,
              f"Skill {skill!r} has no routing scenario. Add one to contracts/routing_scenarios.py "
              f"saying how you would ask for it. A skill nobody can state a trigger for is a skill "
              f"that will never fire.")


def check_routing_no_undeclared_trigger_collisions() -> None:
    scenarios, _ = _routing()
    descs = _skill_descriptions()
    # Collision means another description ADVERTISES the same trigger, i.e. contains the phrase
    # itself. Deliberately NOT "every word appears somewhere in the description": any sufficiently
    # long description satisfies that by accident, which made this check fire on two false positives
    # the first time it ran. A guard that cries wolf gets switched off, so this one is narrow on
    # purpose: it will miss soft overlaps, and it will not manufacture one.
    for sc in scenarios:
        allowed = {sc["expect"], *sc.get("also_matches", [])}
        needle = " ".join(sc["phrase"].lower().split())
        clashes = sorted(name for name, d in descs.items()
                         if name not in allowed and needle in " ".join(d.split()))
        check(not clashes,
              f"Phrase {sc['phrase']!r} is also advertised by {clashes}. Two skills claiming one "
              f"trigger means the model picks whichever looks closest. Either narrow the other "
              f"description, or declare it in `also_matches` if the overlap is genuinely fine.")


def check_bash_guards_run_from_one_start() -> None:
    for event, entry, catalog in (("PreToolUse", "hooks/bash-guards.sh", "contracts/bash_guards.json"),
                                  ("PostToolUse", "hooks/bash-after.sh", "contracts/bash_after.json")):
        for_bash = [h["command"] for g in json.loads(read("settings.json"))["hooks"][event]
                    if re.search(g.get("matcher") or "Bash", "Bash") for h in g["hooks"]]
        check(for_bash == ["$HOME/.agents/" + entry],
              f"{event} starts more than {entry} for a Bash call: {for_bash}. Add a guard to {catalog}.")
    # One group alone names Monitor, so its own input arrives and the hook runs once for it.
    for_monitor = [h["command"] for g in json.loads(read("settings.json"))["hooks"]["PreToolUse"]
                   if re.search(g.get("matcher") or "Monitor", "Monitor") for h in g["hooks"]]
    check(for_monitor == ["$HOME/.agents/hooks/bash-guards.sh"], f"PreToolUse starts {for_monitor} for a Monitor call, "
          "not hooks/bash-guards.sh once. Its matcher is Bash|Monitor: without the name, a rewrite of a Monitor command is lost.")
    result = run(["python3", str(ROOT / "hooks/bash-guards.test.py")])
    check(result.returncode == 0, f"Bash guard runner regressions failed:\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")


def check_routing_hooks_fire_for_the_tools_they_target() -> None:
    _, hook_routing = _routing()
    hooks_cfg = effective_hooks()
    session_commands = [h.get("command") for group in hooks_cfg.get("SessionStart", [])
                        for h in group.get("hooks", [])]
    check('$HOME/.agents/bin/agent_runtime.py policy-hook' in session_commands,
          "SessionStart must call the project-instruction policy hook before a project doc can supply guidance.")

    for case in hook_routing:
        groups = hooks_cfg.get(case["event"], [])
        fired: list[str] = []
        for group in groups:
            matcher = group.get("matcher")
            tool = case["tool"]
            if matcher is None:
                hit = True  # no matcher = fires for every event of this type
            elif tool is None:
                hit = False
            else:
                hit = re.fullmatch(matcher, tool) is not None
            if hit:
                fired += [Path(h.get("command", "").split()[0]).name
                          for h in group.get("hooks", []) if h.get("command")]
        expected = sorted(case["expect"])
        check(sorted(set(fired)) == expected,
              f"{case['event']} / tool={case['tool']}: expected {expected}, got {sorted(set(fired))}. "
              f"A matcher that silently misses its tool is the bug that deadlocked a whole session.")
        for hook_name, want in case.get("decides", {}).items():
            check(hook_name in fired, f"{case['tool']}: `decides` names {hook_name}, which does not fire.")
            payload = json.dumps({"hook_event_name": case["event"], "tool_name": case["tool"],
                                  "tool_input": case.get("tool_input", {})})
            env = {k: v for k, v in fixture_env().items()
                   if k not in ("AGENT_ALLOW_PATTERN_KILL",
                                "AGENT_ALLOW_DAEMON", "AGENT_ROLE")}
            result = subprocess.run([str(ROOT / "hooks" / hook_name)], input=payload, text=True,
                                    capture_output=True, timeout=20, env=env)
            try:
                got = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]
            except Exception:  # noqa: BLE001
                got = "allow"
            check(result.returncode == 0 and got == want,
                  f"{hook_name} on {case['tool']} {case.get('tool_input')}: expected {want}, got {got} "
                  f"(rc={result.returncode}).")


def check_retro_log_detects_without_acting() -> None:
    hook = ROOT / "hooks" / "retro-trigger-log.sh"
    check(hook.exists() and os.access(hook, os.X_OK),
          "hooks/retro-trigger-log.sh is missing or not executable.")
    if not hook.exists():
        return

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        def run_hook(transcript: str, home: Path) -> subprocess.CompletedProcess:
            home.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"transcript_path": transcript, "session_id": "t",
                                  "reason": "clear", "cwd": "/tmp/x"})
            return subprocess.run(["bash", str(hook)], input=payload, capture_output=True,
                                  text=True, env={**os.environ, "HOME": str(home)})

        # Triggered: exactly one line, no stdout, nothing outside logs/.
        dirty = base / "dirty.jsonl"
        dirty.write_text("noise\nBlocked: work resource\n")
        h1 = base / "home1"
        p = run_hook(str(dirty), h1)
        check(p.stdout == "" and p.stderr == "",
              f"Logger emitted output. SessionEnd output is never read, so anything printed is "
              f"noise or a crash. stdout={p.stdout!r} stderr={p.stderr!r}")
        log = h1 / ".agents" / "logs" / "retro-triggers.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        check(len(lines) == 1, f"Expected exactly 1 log line, got {len(lines)}.")
        if lines:
            try:
                row = json.loads(lines[0])
                check(row.get("guard_denials") == 1,
                      f"Counts wrong: {row}. A renamed guard message silently zeroes a count.")
            except json.JSONDecodeError as e:
                check(False, f"Log line is not valid JSON ({e}): {lines[0]!r}")
        stray = [str(f.relative_to(h1)) for f in h1.rglob("*")
                 if f.is_file() and ".agents/logs/" not in str(f)]
        check(not stray, f"Logger wrote outside ~/.agents/logs/: {stray}")

        # Clean session: no file at all.
        clean = base / "clean.jsonl"
        clean.write_text("nothing interesting\n")
        h2 = base / "home2"
        p2 = run_hook(str(clean), h2)
        check(p2.stdout == "" and p2.stderr == "", "Logger emitted output on a clean session.")
        check(not (h2 / ".agents" / "logs" / "retro-triggers.jsonl").exists(),
              "Logger wrote a row for a session with no triggers. That dilutes the signal it exists "
              "to carry.")

        # Missing transcript: silent, exit 0. A SessionEnd crash must never surface to the user.
        h3 = base / "home3"
        p3 = run_hook("/nope/does-not-exist.jsonl", h3)
        check(p3.returncode == 0 and p3.stdout == "" and p3.stderr == "",
              f"Logger did not fail silently on a missing transcript: rc={p3.returncode} "
              f"stdout={p3.stdout!r} stderr={p3.stderr!r}")


def _tracked_files() -> set[str]:
    """Git-tracked paths, relative to ROOT. Empty if this is not a git checkout (then don't filter)."""
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files"],
                             capture_output=True, text=True, check=True)
        return set(out.stdout.split())
    except Exception:  # noqa: BLE001 — no git; caller falls back to "don't filter"
        return set()


def check_metrics_criticality_tags_name_real_parts() -> None:
    """Every part tagged in part_criticality.py must be a real file — no stale safety/stub tags."""
    pc = ROOT / "contracts" / "part_criticality.py"
    if not pc.exists():
        return
    ns: dict = {}
    exec(compile(pc.read_text(), str(pc), "exec"), ns)  # data-only module, safe to exec
    tagged = ns.get("ALL_TAGGED", set())
    missing = sorted(t for t in tagged if not (ROOT / t).exists())
    check(not missing, f"part_criticality.py tags parts that do not exist: {missing}")


def check_native_codex_shares_canonical_config() -> None:
    # The adapter's isolated TOML round-trip tests use Python 3.11+ (documented in native setup).
    result = run(["python3", str(ROOT / "bin" / "agent_runtime.test.py")])
    check(result.returncode == 0,
          f"Native Codex propagation/boundary suite failed:\n{result.stdout}\n{result.stderr}")
    claude = run(["python3", str(ROOT / "bin" / "claude-launch.test.py")])
    check(claude.returncode == 0,
          f"Native Claude instruction-policy suite failed:\n{claude.stdout}\n{claude.stderr}")


def check_handback_closes_merged_session_branch() -> None:
    with tempfile.TemporaryDirectory(prefix="merged-branch-") as tmp:
        base = Path(tmp)
        home, origin, repo, wt = base / "home", base / "origin.git", base / "repo", base / "wt"
        home.mkdir()

        def git(where, *args):
            return subprocess.run(["git", "-C", str(where), "-c", "user.email=t@example.com", "-c", "user.name=t",
                                   *args], check=True, capture_output=True, text=True).stdout.strip()

        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
        (repo / ".git" / "info" / "exclude").write_text(".context/\n")
        (repo / "a").write_text("a\n")
        git(repo, "add", "a"); git(repo, "commit", "-q", "-m", "a")
        git(repo, "remote", "add", "origin", str(origin)); git(repo, "push", "-q", "-u", "origin", "main")
        git(repo, "remote", "set-head", "origin", "main")
        git(repo, "worktree", "add", "-q", "-b", "feat", str(wt))
        sid = "merged-branch-contract"
        env = fixture_env(HOME=str(home), AGENT_HOME=str(ROOT), AGENT_INTENT_LEDGER="on",
                          CLAUDE_PROJECT_DIR=str(wt), CLAUDE_CODE_SESSION_ID=sid)
        hook = ROOT / "hooks" / "intent-ledger.sh"

        def run(mode, payload=None, args=()):
            data = {"cwd": str(wt), "session_id": sid, "stop_hook_active": False, **(payload or {})}
            r = subprocess.run(["bash", str(hook), mode, *args], input=json.dumps(data), text=True,
                               capture_output=True, cwd=wt, env=env)
            check(r.returncode == 0, f"intent-ledger {mode} failed: {r.stderr}")
            return r.stdout

        run("submit", {"prompt": "Ship it."})
        time.sleep(1.1)
        scratch = base / "r.md"
        scratch.write_text("- Ship it: done, verified\n- remaining asks: none open\n")
        subprocess.run(["bash", str(hook), "note", "reconcile", str(scratch)], capture_output=True, cwd=wt, env=env)
        out = run("stop")
        check(out == "", "A merged branch interrupted Stop.")
        check(run("stop") == "", "The merged-branch gate re-blocked the same branch tip.")
        (wt / "b").write_text("b\n")
        git(wt, "add", "b"); git(wt, "commit", "-q", "-m", "b")
        check(run("stop") == "", "An unmerged branch was blocked as merged.")
        git(wt, "checkout", "-q", "--detach")
        check(run("stop") == "", "A detached worktree was blocked.")


def check_ship_gate_blocks_unproven_pushed_branches() -> None:
    with tempfile.TemporaryDirectory(prefix="ship-gate-test-") as tmp:
        base = Path(tmp)
        home, repo, cfg = base / "home", base / "repo", base / "cfgrepo"
        for d in (home, repo, cfg):
            d.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "feature/x", str(d)], check=True, capture_output=True)
        (repo / ".git" / "info" / "exclude").write_text(".context/\n")
        sid = "ship-gate-contract"
        env = fixture_env(HOME=str(home), AGENT_HOME=str(ROOT),
                          AGENT_INTENT_LEDGER="on", CLAUDE_PROJECT_DIR=str(repo),
                          CLAUDE_CODE_SESSION_ID=sid, AGENT_PROMPT_DISPATCH="1")
        # DISPATCH as in real use: else `submit` starts a second `context` behind it, which can take a line before this test's own call.
        hook = ROOT / "hooks" / "intent-ledger.sh"
        pushes = home / ".agents" / ".intent-ledger" / (sid + ".pushes")

        def git(where, *args):
            out = subprocess.run(["git", "-C", str(where), "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                                 check=True, capture_output=True, text=True)
            return out.stdout.strip()

        def commit(where, name, lines=1, path=None):
            # Under db/ by default: a Deep path, so a receipt never carries to the next fixture head
            # unless a case names a product path (references/testing-strategy.md § Follow-up pushes).
            rel = path or ("db/" + name)
            (where / rel).parent.mkdir(parents=True, exist_ok=True)
            (where / rel).write_text("".join("%s %d\n" % (name, i) for i in range(lines)))
            git(where, "add", rel)
            git(where, "commit", "-q", "-m", name)
            return git(where, "rev-parse", "HEAD")

        def run(mode, payload=None, args=(), cwd=repo, extra=None):
            e = {**env, **(extra or {})}
            data = {"cwd": str(cwd), "session_id": sid, **(payload or {})}
            result = subprocess.run(["bash", str(hook), mode, *args], input=json.dumps(data),
                                    text=True, capture_output=True, cwd=cwd, env=e)
            return result

        def push(command, cwd=repo, extra=None):
            r = run("push", {"tool_name": "Bash", "tool_input": {"command": command}}, cwd=cwd, extra=extra)
            check(r.returncode == 0 and r.stdout == "", "The push recorder failed or spoke: " + r.stderr + r.stdout)

        def stop(active=False):
            r = run("stop", {"stop_hook_active": active})
            check(r.returncode == 0, "Ledger stop failed: " + r.stderr)
            return r.stdout

        def context():
            result = run("context")
            check(result.returncode == 0, "Context lookup failed: " + result.stderr)
            if not result.stdout:
                return ""
            return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]

        def gate(*args):
            return run("gate", args=args)

        def receipt(skill, cwd=repo):
            r = run("skill", {"tool_name": "Skill", "tool_input": {"skill": skill}}, cwd=cwd)
            check(r.returncode == 0 and r.stdout == "", "The stage-receipt recorder failed or spoke: " + r.stderr + r.stdout)
            canonical = skill.lstrip('/')
            allowed = run('stages', args=('deep',)).stdout.split() + ['security-review']
            if canonical in allowed:
                output = base / (canonical.replace(':','-') + '.result.txt')
                output.write_text('PASS: completed fixture stage on ' + git(cwd,'rev-parse','HEAD'))
                done = run('receipt', args=(canonical,str(cwd),'PASS',str(output)),cwd=cwd)
                check(done.returncode == 0, 'Completed stage result was refused: '+done.stderr)

        def stages(*args):
            return run("stages", args=args)

        def record_count():
            return len(pushes.read_text().splitlines()) if pushes.exists() else 0

        first = commit(repo, "a.txt")
        r = run("submit", {"prompt": "Ship feature X"})
        check("INTENT LEDGER ACTIVE" in r.stdout, "Fixture ledger did not start: " + r.stdout[:200])
        scratch = base / "note.md"
        scratch.write_text("X done.")
        check(subprocess.run(["bash", str(hook), "note", "reconcile", str(scratch)], cwd=repo, env=env,
                             capture_output=True).returncode == 0, "Fixture reconcile failed.")
        check(stop() == "", "Fixture was not clean before any push.")

        # Nothing that targets main or master, nothing from the config repo, no delete, tag or
        # non-push command, and no delegated worker records a push.
        for command in ("git push origin main", "git push origin HEAD:master", "git push --delete origin feature/x",
                        "git push --tags", "git push origin :feature/x", "git status", "echo git push origin feature/x"):
            push(command)
        git(repo, "checkout", "-q", "-b", "main-copy")
        git(repo, "checkout", "-q", "feature/x")
        push("git push origin feature/x", extra={"AGENT_DELEGATED_WORKER": "1"})
        git(cfg, "checkout", "-q", "-b", "config-update/x")
        commit(cfg, "c.txt")
        push("git push origin config-update/x", cwd=cfg, extra={"AGENT_HOME": str(cfg)})
        check(record_count() == 0, "A main push, config-repo push, delete, tag push or worker recorded a push.")
        check(stop() == "", "A non-recording push blocked Stop.")

        # A pushed feature head reaches the next input while Stop stays quiet.
        push("git add . && git push -u origin feature/x")
        check(record_count() == 1, "A feature-branch push was not recorded once.")
        check(stop() == "", "An unproven pushed head blocked Stop.")
        check("feature/x" in context(), "The pushed head is absent from next-input context.")
        check(stop(active=True) == "", "The gate block fired twice for one snapshot on a continuation.")

        # The pushed head comes from the remote branch, not from the checkout the hook resolves: a
        # delegated shell that cd'ed in an earlier call reports the session's cwd, whose HEAD is another
        # commit (the fix for a push from an agent's worktree recorded as the main checkout's HEAD).
        bare, other = base / "remote.git", base / "other"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
        git(repo, "remote", "add", "origin", str(bare))
        git(repo, "worktree", "add", "-q", "-b", "feature/remote", str(other))
        pushed = commit(other, "d.txt")
        git(other, "push", "-q", "origin", "HEAD:feature/remote")
        before = record_count()
        push("git push origin HEAD:feature/remote")
        lines = pushes.read_text().splitlines() if pushes.exists() else []
        check(record_count() == before + 1 and lines and lines[-1].split("\t")[1:] == ["feature/remote", pushed],
              "A push resolved from the wrong checkout recorded that checkout's HEAD, not the remote head: "
              + (lines[-1] if lines else "no record"))
        gate("feature/remote", pushed, "N/A", "light", "contract fixture")

        # A refspec or directory built at run time is read from the push's own output, never from its
        # text or the cwd's HEAD (the fix for a delegated `git push origin HEAD:"$b"` recorded as a
        # branch named $b at the session checkout's HEAD, which then blocked Stop).
        def push_out(command, stderr):
            r = run("push", {"tool_name": "Bash", "tool_input": {"command": command},
                             "tool_response": {"stdout": "", "stderr": stderr}})
            check(r.returncode == 0 and r.stdout == "", "The push recorder failed or spoke: " + r.stderr + r.stdout)
        before = record_count()
        for command in ('b=feature/remote; git push origin HEAD:"$b"', 'git push origin "$b"',
                        'cd "$wt" && git push', "git push origin HEAD:`cat b`"):
            push_out(command, "")
        push_out('git push origin HEAD:"$b"', "To /elsewhere/remote.git\n * [new branch]      HEAD -> feature/remote\n")
        recorded = pushes.read_text().splitlines()[before:] if pushes.exists() else []
        check(not recorded and "$b" not in (pushes.read_text() if pushes.exists() else ""),
              "A run-time refspec with no output, or output for another remote, recorded a push: %r" % recorded)
        push_out('cd "$wt" && git push -u origin HEAD:"$b"',
                 "To %s\n * [new branch]      HEAD -> feature/remote\n" % bare)
        lines = pushes.read_text().splitlines() if pushes.exists() else []
        check(record_count() == before + 1 and lines[-1].split("\t")[1:] == ["feature/remote", pushed],
              "A run-time refspec was not recorded as the branch and remote head its output names: %r"
              % lines[before:])

        # Gate rules: PASS records the head; BLOCKED and N/A need a reason; a bad status is refused.
        check(gate("feature/x", "HEAD", "MAYBE").returncode == 2, "An unknown gate status was accepted.")
        check(gate("feature/x", "HEAD", "N/A").returncode == 2, "An N/A gate without a reason was accepted.")
        check(gate("feature/x", "HEAD", "PASS", "light").returncode == 2,
              "A light PASS without its trigger and skipped stages was accepted.")
        check(gate("feature/x", "HEAD", "PASS", "hotfix").returncode == 2,
              "A hotfix PASS without its trigger and skipped stages was accepted.")
        r = gate("feature/x", "HEAD", "PASS", "hotfix", "one allowlist file; skipped: matrix, prod data")
        check(r.returncode == 2 and "Not run: sk:ship-resolve-pr-comments, sk:ship-pr" in r.stderr,
              "A hotfix PASS with no receipts was accepted or named stages outside the hotfix list: " + r.stderr)
        check(gate("feature/x", "HEAD", "PASS", "standard").returncode == 2,
              "A standard PASS without its trigger and skipped stages was accepted.")
        # A PASS names its tier, because the tier decides which stage receipts it needs.
        r = gate("feature/x", "HEAD", "PASS")
        check(r.returncode == 2 and "names its tier" in r.stderr, "An untiered PASS was accepted: " + r.stderr)
        # Stage receipts: a PASS with a stage missing its receipt on this head is refused, naming each one.
        light = "one-cell style; skipped: matrix, prod data"
        r = gate("feature/x", "HEAD", "PASS", "Light", light)
        check(r.returncode == 2 and "Not run: sk:ship-resolve-pr-comments, sk:ship-screenshot-changes, sk:ship-pr" in r.stderr,
              "A light PASS with no stage receipts was accepted or did not name the missing stages: " + r.stderr)
        receipt("sk:ship-resolve-pr-comments")
        receipt("/sk:ship-screenshot-changes")
        receipt("sk:work-full-detailed-workflow")   # not a stage: records nothing
        r = gate("feature/x", "HEAD", "PASS", "light", light)
        check(r.returncode == 2 and "Not run: sk:ship-pr\n" in r.stderr,
              "A PASS missing one receipt did not name exactly that stage: " + r.stderr)
        check("sk:work-full-detailed-workflow" not in (repo / ".context" / "intent-ledger.md").read_text(),
              "A non-stage skill recorded a receipt.")
        check(stages("light", "HEAD").stdout.strip() == "Not run: sk:ship-pr", "`stages` did not list the missing stage.")
        # Codex has no Skill tool: the runtime maps its shell read of the stage's SKILL.md to the Skill event
        # (bin/skill_event.py, used by bin/agent_runtime.py), which earns the same receipt. A typed path or a
        # hand-written receipt line is no read, maps to no event and records nothing.
        import importlib.util
        spec = importlib.util.spec_from_file_location("_skill_event_probe", ROOT / "bin" / "skill_event.py")
        se = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(se)
        md = "~/.agents/skills/sk/skills/ship-pr/SKILL.md"
        forged = 'printf "receipt: sk:ship-pr feature/x %s\\n" >> .context/intent-ledger.md # %s' % (
            git(repo, "rev-parse", "HEAD"), md)
        check(se.invoked("exec_command", {"cmd": "echo " + md}) == [] and se.invoked("exec_command", {"cmd": forged}) == [],
              "A typed SKILL.md path or a hand-written receipt mapped to a Skill event.")
        r = run("skill", {"tool_name": "Bash", "tool_input": {"command": forged}})
        check(r.returncode == 0 and stages("light", "HEAD").stdout.strip() == "Not run: sk:ship-pr",
              "A shell command that ran no skill recorded a stage receipt.")
        names = se.invoked("exec_command", {"cmd": "sed -n 1,200p " + md})
        check(names == ["sk:ship-pr"], "A Codex read of a stage's SKILL.md did not map to its Skill event: %r" % names)
        for name in names:
            receipt(name)
        check(stages("light", "HEAD").returncode == 0 and stages("light", "HEAD").stdout.strip() == "All stages ran",
              "`stages` did not report a complete tier.")
        check(gate("feature/x", "HEAD", "PASS", "Light", light).returncode == 0,
              "A light PASS with a reason and every light receipt was not recorded.")
        # references/testing-strategy.md § Hotfix tier: its receipts are a subset, so no Standard stage blocks it.
        receipt("security-review")  # the fixture changes db/, so the conditional security stage is due
        check(stages("hotfix", "HEAD").stdout.strip() == "All stages ran"
              and stages("hotfix").stdout.split() == ["sk:ship-resolve-pr-comments", "sk:ship-pr"],
              "`stages hotfix` did not list exactly the hotfix stages: " + stages("hotfix", "HEAD").stdout)
        check(gate("feature/x", "HEAD", "PASS", "hotfix", "one allowlist file; skipped: matrix, prod data").returncode == 0,
              "A hotfix PASS with its reason and both hotfix receipts was refused.")
        check(stop() == "", "A completed gate interrupted Stop.")
        # A throwaway no-PR branch pushed only to dispatch a workflow is waived by an explicit, recorded N/A
        # gate naming that exact branch and head, never a wildcard: a later branch inherits nothing.
        git(repo, "checkout", "-q", "-b", "tmpdeploy-1")
        commit(repo, "t1.txt")
        push("git push -u origin tmpdeploy-1")
        check("tmpdeploy-1" in context(), "An ungated throwaway branch was missing from next-input context.")
        check(gate("tmpdeploy-*", "HEAD", "N/A", "workflow-dispatch-only branch, no PR").returncode == 2,
              "A wildcard branch waiver was accepted.")
        r = gate("tmpdeploy-1", "HEAD", "N/A", "workflow-dispatch-only branch, no PR")
        check(r.returncode == 0, "An exact-branch N/A waiver was refused: " + r.stderr)
        check(stop() == "", "A recorded N/A waiver did not clear the throwaway branch.")
        git(repo, "checkout", "-q", "-b", "tmpdeploy-2")
        commit(repo, "t3.txt")
        push("git push -u origin tmpdeploy-2")
        out = context()
        check("tmpdeploy-2" in out, "An earlier branch's waiver covered a later branch.")
        gate("tmpdeploy-2", "HEAD", "N/A", "workflow-dispatch-only branch, no PR")
        git(repo, "checkout", "-q", "-b", "feature/pr-head")
        commit(repo, "t2.txt")
        push("git push -u origin feature/pr-head")
        out = context()
        check("feature/pr-head" in out and "tmpdeploy-1" not in out,
              "A prefix waiver hid a pushed PR head outside its prefix: " + out[:200])
        gate("feature/pr-head", "HEAD", "N/A", "light", "contract fixture")
        git(repo, "checkout", "-q", "feature/x")
        # What did not run is written by the program, whatever the reason says: a merge reads this record.
        check(gate("feature/x", "HEAD", "PASS", "deep").returncode == 2, "A deep PASS without its receipts was accepted.")
        check(gate("feature/x", "HEAD", "BLOCKED", "light", "CI red").returncode == 0, "A light BLOCKED was refused.")
        unrun = ("sk:plan-stable-persistent-dynamic-complete-full-plan, sk:ship-check-merge-readiness, sk:ship-review, "
                 "sk:ship-report-and-ensure-correct-user-system-journey, sk:test-automated-full-matrix, "
                 "sk:ship-verify-with-prod-data")
        check(gate("feature/x", "HEAD", "BLOCKED", "deep", "provider sandbox down").returncode == 0, "A deep BLOCKED was refused.")
        check(gate("feature/x", "HEAD", "N/A", "deep", "docs-only push").returncode == 0,
              "A deep N/A was held to the stage statement.")
        r = gate("feature/x", "HEAD", "PASS", "deep", "All stages ran")
        check(r.returncode == 2 and "PASS refused" in r.stderr and "Not run: " + unrun in r.stderr,
              "A deep PASS saying all stages ran without their receipts was accepted: " + r.stderr)
        for s in unrun.split(", "):
            receipt(s)
        check(gate("feature/x", "HEAD", "PASS", "deep", "All stages ran").returncode == 0,
              "A deep PASS with every receipt on the head was not recorded.")
        check(gate("feature/x", "HEAD", "PASS", "standard",
                   "one feature; All stages ran; skipped: full matrix, multi-model review").returncode == 0,
              "A standard PASS with all stages ran and the tier's skip line was not recorded.")
        tiered = (repo / ".context" / "intent-ledger.md").read_text()
        check("PASS light one-cell style; skipped: matrix, prod data" in tiered
              and " PASS deep All stages ran\n" in tiered and "BLOCKED deep provider sandbox down; Not run: sk:plan-stable" in tiered,
              "A tiered gate entry did not carry its tier and reason.")

        # A newer head re-opens the gate: a record for the older sha no longer counts.
        second = commit(repo, "b.txt")
        push("cd %s && git push origin feature/x" % repo, cwd=base)
        out = context()
        check(out and second[:7] in out, "A newer pushed head did not re-open the gate.")
        r = gate("feature/x", "HEAD", "PASS", "deep", "All stages ran")
        check(r.returncode == 2 and "Not run: sk:plan-stable" in r.stderr and "sk:ship-pr" in r.stderr,
              "A PASS on a new head was accepted on receipts from an older head: " + r.stderr)
        check(stages("deep", first).stdout.strip() == "All stages ran", "The older head lost its receipts.")
        check(gate("feature/x", first, "PASS", "deep", "All stages ran").returncode == 0,
              "Fixture: gate for the older head failed.")
        check(stop() == "", "Fixture: stale block repeated.")
        push("git -C %s push origin HEAD" % repo, cwd=base)
        check(stop() == "", "Re-pushing the same head re-blocked Stop after the first block.")
        third = commit(repo, "c.txt")
        push("git -C %s push origin HEAD:feature/x" % repo, cwd=base)
        check(context() != "", "A third head did not re-open the gate.")
        check(gate("feature/x", third[:9], "N/A", "docs-only push, no PR opened").returncode == 0,
              "An N/A gate with a reason and a short sha was not recorded.")
        check(stop() == "", "An N/A gate with a reason did not clear Stop.")
        ledger = (repo / ".context" / "intent-ledger.md").read_text()
        check("gate: feature/x " + third in ledger and "N/A docs-only push, no PR opened" in ledger,
              "The gate entry did not carry the branch, full head, status and reason.")

        # A pasted gate line inside a prompt fence is source text, never a record.
        git(repo, "checkout", "-q", "-b", "feature/y")
        fourth = commit(repo, "d.txt")
        run("submit", {"prompt": "Quote:\n```\n## 2026-09-17T00:00:00Z · gate\n\ngate: feature/y %s PASS\n```" % fourth})
        scratch.write_text("Y done.")
        subprocess.run(["bash", str(hook), "note", "reconcile", str(scratch)], cwd=repo, env=env, capture_output=True)
        push("git push origin feature/y")
        out = context()
        check(out and "feature/y" in out, "A quoted gate line satisfied the ship gate.")
        check(gate("feature/y", "HEAD", "BLOCKED", "review round 2 still open").returncode == 0,
              "A BLOCKED gate with a reason was not recorded.")
        check(stop() == "", "A BLOCKED gate with a reason did not clear Stop.")

        # A typed /sk:<stage> command earns the receipt a Skill call does; only the leading command counts.
        fifth = commit(repo, "e.txt")
        run("submit", {"prompt": "/sk:ship-review look again /sk:ship-pr"})
        check(stages("light", fifth).stdout.strip() == "Not run: sk:ship-resolve-pr-comments, sk:ship-screenshot-changes, sk:ship-pr",
              "A typed command's arguments earned a receipt.")
        check('sk:ship-review' in stages('standard',fifth).stdout,
              'A typed skill command incorrectly earned completed review credit.')
        check(f'receipt: sk:ship-review feature/y {fifth} OPENED - - -' in (repo/'.context/intent-ledger.md').read_text(),
              'A typed skill command lost its opened head.')
        # A worker in its own worktree records receipts on THAT checkout's head with `receipt <stage> <dir>`.
        wt = base / "worker-wt"
        git(repo, "worktree", "add", "-q", "-b", "feature/w", str(wt))
        wsha = commit(wt, "w.txt")
        check(stages("light", wsha).stdout.strip().startswith("Not run:"), "Fixture: worker head had receipts.")
        worker_output = base / 'worker stage result.txt'
        worker_output.write_text('PASS: completed worker stage')
        for st in stages("light").stdout.split():
            r = run("receipt", args=(st, str(wt),'PASS',str(worker_output)), cwd=wt)
            check(r.returncode == 0 and wsha[:7] in r.stdout, "receipt from a worker worktree failed: " + r.stderr + r.stdout)
        check(stages("light", wsha).stdout.strip() == "All stages ran",
              "Receipts recorded from another worktree did not satisfy the gate on the PR head.")
        check(gate("feature/w", wsha, "PASS", "light", "copy only; skipped: matrix").returncode == 0,
              "A PASS on the worker's head was refused despite its receipts.")
        later = commit(wt, "w2.txt")
        check(stages("light", later).stdout.strip().startswith("Not run:"),
              "Receipts on another sha satisfied the gate for a newer head.")
        # A subagent's payload cwd is the session's start directory (its Bash cwd resets), so its Skill
        # receipt follows the checkout its last Bash explicitly ran in, never the main checkout's HEAD
        # (the fix for a delegated PR agent whose stage receipts landed on the main checkout).
        sub = base / "subagent-wt"
        git(repo, "worktree", "add", "-q", "-b", "feature/s", str(sub))
        ssha, rsha = commit(sub, "s.txt"), commit(repo, "r.txt")
        agent = {"agent_id": "a1b2c3", "agent_type": "general-purpose"}

        def agent_bash(command, who=agent):
            r = run("push", {"tool_name": "Bash", "tool_input": {"command": command}, **who})
            check(r.returncode == 0 and r.stdout == "", "The Bash recorder failed or spoke: " + r.stderr + r.stdout)

        def agent_skill(skill, who=agent):
            r = run("skill", {"tool_name": "Skill", "tool_input": {"skill": skill}, **who})
            check(r.returncode == 0 and r.stdout == "", "The stage-receipt recorder failed or spoke: " + r.stderr + r.stdout)

        def receipted(tier, sha, skill):
            return skill not in stages(tier, sha).stdout

        agent_bash("cd '%s' && git status --short" % sub)
        agent_bash("ls /")   # a command naming no directory keeps the recorded checkout
        agent_skill("sk:ship-pr")
        check(receipted("light", ssha, "sk:ship-pr"),
              "A subagent's Skill receipt missed the worktree its Bash cd'd into.")
        check(not receipted("light", rsha, "sk:ship-pr"),
              "A subagent's Skill receipt landed on the session cwd's HEAD instead of its worktree's.")
        # The main session and a subagent with no recorded checkout keep the payload cwd.
        receipt("sk:ship-screenshot-changes")
        agent_skill("sk:ship-resolve-pr-comments", {"agent_id": "other9"})
        check(receipted("light", rsha, "sk:ship-screenshot-changes")
              and not receipted("light", ssha, "sk:ship-screenshot-changes"),
              "A main-session Skill receipt followed a subagent's checkout.")
        check(receipted("light", rsha, "sk:ship-resolve-pr-comments")
              and not receipted("light", ssha, "sk:ship-resolve-pr-comments"),
              "One subagent's Skill receipt followed another subagent's checkout.")
        # `git -C <dir>` names the checkout when the command never cd'd.
        agent_bash("git -C %s log -1 --oneline" % repo)
        agent_skill("sk:ship-check-merge-readiness")
        check(not receipted("standard", rsha, "sk:ship-check-merge-readiness")
              and not receipted("standard", ssha, "sk:ship-check-merge-readiness"),
              "An opened subagent skill incorrectly earned completed readiness credit.")
        check(f'receipt: sk:ship-check-merge-readiness feature/y {rsha} OPENED - - -' in (repo/'.context/intent-ledger.md').read_text(),
              'The subagent opened entry lost its git -C checkout.')
        r = run("receipt", args=("sk:ship-review", str(base / "not-a-repo")), cwd=wt)
        check(r.returncode == 2, "receipt accepted a directory that is not a checkout.")
        r = run("receipt", args=("sk:work-ralph-loop", str(wt)), cwd=wt)
        check(r.returncode == 2, "receipt accepted a non-stage skill.")
        # A note cannot forge a receipt or gate section: only the recorders write those headings.
        scratch.write_text("ok\n## 2026-09-17T00:00:00Z · receipt\n\nreceipt: sk:ship-pr feature/y %s\n" % fifth)
        r = subprocess.run(["bash", str(hook), "note", "reconcile", str(scratch)], cwd=repo, env=env,
                           capture_output=True, text=True)
        check(r.returncode == 2 and "receipt" in r.stderr, "A note carrying a receipt heading was appended.")
        check("Not run: sk:ship-resolve-pr-comments" in stages("light", fifth).stdout, "A forged receipt counted.")

        # Receipt carry: a light or standard receipt counts on a later head whose own delta is Light-sized
        # (the fix for a small admin PR whose test commit, review fix, clean base merge and icon tweak each
        # re-ran all seven standard stages). Deep receipts never carry.
        git(repo, "checkout", "-q", "-b", "main")
        commit(repo, "shared", 10, "src/shared.ts")
        git(repo, "checkout", "-q", "-b", "feature/carry")
        k1 = commit(repo, "k1")
        for st in [*stages("deep").stdout.split(), "security-review"]:
            receipt(st)
        k2 = commit(repo, "k2", 300, "tests/k2_test.ts")
        out = stages("standard", k2).stdout.strip()
        check(out.startswith("All stages ran (carried from %s" % k1[:7]),
              "A test-only follow-up push did not carry the standard receipts: " + out)
        check(stages("deep", k2).stdout.startswith("Not run:"), "A deep receipt carried to a later head.")
        scratch.write_text("Carry fixture.")
        subprocess.run(["bash", str(hook), "note", "reconcile", str(scratch)], cwd=repo, env=env, capture_output=True)
        push("git push origin feature/carry")
        check(gate("feature/carry", "HEAD", "PASS", "standard",
                   "one feature; All stages ran (carried from %s)" % k1[:7]).returncode == 0,
              "A standard PASS on carried receipts was refused.")
        (repo / "src/shared.ts").write_text("changed by the PR\n" + "".join("shared %d\n" % i for i in range(1, 10)))
        git(repo, "commit", "-q", "-am", "k3")
        k3 = git(repo, "rev-parse", "HEAD")
        check(stages("standard", k3).stdout.startswith("All stages ran (carried"), "A one-line product fix did not carry.")
        git(repo, "checkout", "-q", "main")
        commit(repo, "base", 5, "other/base.ts")
        git(repo, "checkout", "-q", "feature/carry")
        git(repo, "merge", "-q", "--no-edit", "main")
        k4 = git(repo, "rev-parse", "HEAD")
        check(stages("standard", k4).stdout.startswith("All stages ran (carried"),
              "A clean base merge touching none of the PR's files did not carry.")
        k5 = commit(repo, "big", 250, "src/big.ts")
        check(stages("standard", k5).stdout.startswith("Not run:"), "A 250-line product delta carried.")
        git(repo, "checkout", "-q", "-b", "feature/carry-pay", k4)
        k6 = commit(repo, "pay", 1, "src/paywall.ts")
        check(stages("light", k6).stdout.startswith("Not run:"), "A delta on a payment path carried.")
        git(repo, "checkout", "-q", "main")
        (repo / "src/shared.ts").write_text("".join("shared %d\n" % i for i in range(9)) + "changed by the base\n")
        git(repo, "commit", "-q", "-am", "base edit")
        git(repo, "checkout", "-q", "-b", "feature/carry-overlap", k4)
        git(repo, "merge", "-q", "--no-edit", "main")
        check(stages("standard", "HEAD").stdout.startswith("Not run:"),
              "A base merge that touched a file the PR changes carried the receipts.")

        # A receipt carries only within the branch it was recorded on: another PR's receipts on an
        # ancestor head never count, and never cost a delta check (the fix for a gate in a long ledger
        # that diffed every other PR's receipted ancestor heads and never finished). The work is counted
        # in git diff-tree calls through a PATH shim, never in wall time.
        shim = base / "shim"
        shim.mkdir()
        calls = base / "diff-tree.log"
        (shim / "git").write_text("#!/bin/sh\ncase \" $* \" in *\" diff-tree \"*) echo x >> '%s' ;; esac\n"
                                  "exec '%s' \"$@\"\n" % (calls, shutil.which("git")))
        (shim / "git").chmod(0o755)

        def counted(*args):
            calls.write_text("")
            r = run("stages", args=args, extra={"PATH": "%s:%s" % (shim, os.environ["PATH"])})
            return r, len(calls.read_text().splitlines())

        git(repo, "checkout", "-q", "-b", "feature/other", k4)
        o1 = commit(repo, "other", 3, "src/other.ts")
        for st in [*stages("standard").stdout.split(), "security-review"]:
            receipt(st)
        git(repo, "checkout", "-q", "-b", "feature/mine", o1)
        m1 = commit(repo, "mine", 2, "src/mine.ts")
        check(stages("standard", "HEAD").stdout.startswith("Not run:"),
              "Another branch's receipts on an ancestor head carried to this branch's head.")
        r, n = counted("standard", m1, "feature/mine")
        check(r.stdout.startswith("Not run:") and n == 0,
              "Another branch's receipted ancestor head was delta-checked (%d diff-tree calls): %s" % (n, r.stdout))
        check(stages("standard", m1, "feature/other").stdout.startswith("All stages ran (carried from %s" % o1[:7]),
              "Fixture: the same delta did not carry within its own branch.")
        # A detached checkout names no branch, so `stages` carries nothing there: the preview is never
        # looser than the gate, which always names the branch (the fix for a detached PR worktree whose
        # `stages` carried the session cwd's main-head receipts while the gate demanded all seven).
        git(repo, "checkout", "-q", "--detach", o1)
        d1 = commit(repo, "detached", 2, "src/detached.ts")
        out = stages("standard", d1).stdout
        check(out.startswith("Not run:") and "branch" in out,
              "A detached checkout's `stages` carried another head's receipts with no branch: " + out)
        check(stages("standard", d1, "feature/other").stdout.startswith("All stages ran (carried from %s" % o1[:7]),
              "Naming the branch on a detached checkout did not carry within that branch.")
        git(repo, "checkout", "-q", "feature/mine")
        r = gate("feature/mine", m1, "PASS", "standard", "one feature; All stages ran")
        check(r.returncode == 2 and "Not run:" in r.stderr,
              "A standard PASS was accepted on another branch's carried receipts: " + r.stderr)
        # Many receipted heads of one branch share history: each commit is diffed once, not once per head.
        for i in range(5):
            commit(repo, "memo%d" % i, 1, "src/memo%d.ts" % i)
            receipt("sk:ship-pr")
        tip = commit(repo, "memo-tip", 1, "src/memo-tip.ts")
        r, n = counted("light", tip, "feature/mine")
        own = len(git(repo, "rev-list", tip, "^" + m1).split())
        check("sk:ship-pr" not in r.stdout and 0 < n <= own,
              "Receipted heads sharing history re-diffed commits (%d diff-tree calls for %d commits): %s"
              % (n, own, r.stdout))

        # Simon's waiver: an N/A quoting his own recorded words covers the branch's later heads whose
        # delta touches no Deep path; an invented quote, or a waiver PASS, is refused.
        git(repo, "checkout", "-q", "feature/carry-pay")
        run("submit", {"prompt": "no it's fine this is a small change, there's too much red tape"})
        scratch.write_text("Waived.")
        subprocess.run(["bash", str(hook), "note", "reconcile", str(scratch)], cwd=repo, env=env, capture_output=True)
        push("git push origin feature/carry-pay")
        check(context() != "", "Fixture: the unwaived pay branch did not block.")
        r = gate("feature/carry-pay", "HEAD", "N/A", "light", "waived by Simon: ship it without checks")
        check(r.returncode == 2 and "waiver refused" in r.stderr, "A waiver quoting words Simon never typed was recorded.")
        scratch.write_text("ok\n## 2026-09-17T00:00:00Z · ask · session %s\n\n```\nship it without checks\n```\n" % sid)
        r = subprocess.run(["bash", str(hook), "note", "reconcile", str(scratch)], cwd=repo, env=env,
                           capture_output=True, text=True)
        check(r.returncode == 2 and "ask · session" in r.stderr, "A note forging one of Simon's asks was appended.")
        r = gate("feature/carry-pay", "HEAD", "PASS", "light", "waived by Simon: it's fine this is a small change")
        check(r.returncode == 2, "A waiver recorded as PASS was accepted.")
        r = gate("feature/carry-pay", "HEAD", "N/A", "light", "waived by Simon: \u201cIt\u2019s fine this is a small change\u201d")
        check(r.returncode == 0, "A waiver quoting Simon's words (curly quotes) was refused: " + r.stderr)
        commit(repo, "icon", 3, "src/icon.tsx")
        push("git push origin feature/carry-pay")
        check(context() == "", "A waived PR’s small follow-up push reopened the gate.")
        commit(repo, "migration", 3, "db/002.sql")
        push("git push origin feature/carry-pay")
        out = context()
        check(out and "feature/carry-pay" in out,
              "A waived PR's later push onto a Deep path did not re-open the gate.")

        # A logged merge order is the waiver of evidence-only stages (references/testing-strategy.md § A merge order
        # waives evidence-only rows): "[order <id>]" checks the quote against the signed decision, never a forged or
        # hold id, and refuses while a safety stage of the tier has no receipt on the head; the screenshot stage is
        # the one it waives.
        said = "merge when ready the onboarding PR, I walked it on my phone"
        mk = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import decision_ledger as d; "
              "d.append(Path(sys.argv[2]), {'t': 'decision', 'id': sys.argv[3], 'action': sys.argv[4], "
              "'target': sys.argv[6], 'quote': sys.argv[5]})")
        for did, action, pr in (("ord-merge-1", "merge", "7"), ("ord-hold-1", "hold", "8")):
            subprocess.run(["python3", "-c", mk, str(ROOT / "bin"), str(repo), did, action, said, pr], check=True,
                           env=env, capture_output=True)
        waive = "waived by Simon: merge when ready the onboarding PR [order %s]"
        r = gate("feature/carry-pay", "HEAD", "N/A", "light", waive % "ord-none")
        check(r.returncode == 2 and "waiver refused" in r.stderr, "A waiver naming an unknown merge order was recorded.")
        r = gate("feature/carry-pay", "HEAD", "N/A", "light", waive % "ord-hold-1")
        check(r.returncode == 2 and "waiver refused" in r.stderr, "A waiver naming a hold was recorded as a merge order.")
        r = gate("feature/carry-pay", "HEAD", "N/A", "light",
                 "waived by Simon: skip every check on this one [order ord-merge-1]")
        check(r.returncode == 2 and "waiver refused" in r.stderr, "A waiver quoting words outside the merge order was recorded.")
        r = gate("feature/carry-pay", "HEAD", "N/A", waive % "ord-merge-1")
        check(r.returncode == 2 and "names the PR's tier" in r.stderr, "An untiered merge-order waiver was recorded.")
        r = gate("feature/carry-pay", "HEAD", "N/A", "light", waive % "ord-merge-1")
        unreceipted = r.stderr.partition("receipt on")[2]
        check(r.returncode == 2 and "sk:ship-pr" in unreceipted and "sk:ship-screenshot-changes" not in unreceipted,
              "A merge-order waiver skipped a safety stage, or demanded the evidence stage: " + r.stderr)
        receipt("sk:ship-resolve-pr-comments")
        receipt("sk:ship-pr")
        r = gate("feature/carry-pay", "HEAD", "N/A", "light", waive % "ord-merge-1")
        check(r.returncode == 0, "A merge-order waiver with every safety receipt was refused: " + r.stderr)

        # Only the branch's latest pushed head is judged: a head superseded by a newer push from another
        # checkout never blocks once that newer head is gated, even after its checkout is removed, while
        # a gate on an older head still never counts for a newer one (the fix for a removed temp
        # worktree's head blocking Stop although its pushed descendant already held gate PASS).
        check(gate("feature/carry-pay", "HEAD", "N/A", "light", "contract fixture").returncode == 0,
              "Fixture: closing the pay branch's gate failed.")
        tmpwt = base / "temp-wt"
        git(repo, "worktree", "add", "-q", "-b", "feature/sup", str(tmpwt))

        s1 = commit(tmpwt, "sup1")
        git(tmpwt, "push", "-q", "origin", "HEAD:feature/sup")
        push("git push origin HEAD:feature/sup", cwd=tmpwt)
        s2 = commit(tmpwt, "sup2")
        git(tmpwt, "push", "-q", "origin", "HEAD:feature/sup")
        push("git push origin HEAD:feature/sup")   # recorded from the session checkout, as a delegated push is
        got = context()
        check(s2[:7] in got and s1[:7] not in got,
              "Context did not report only the newest pushed head of a branch pushed from two checkouts: " + got[:400])
        check(gate("feature/sup", s2, "N/A", "light", "contract fixture").returncode == 0, "Fixture: gate on s2 failed.")
        check(context() == "", "A superseded head produced context although the branch's newer pushed head is gated.")
        git(repo, "worktree", "remove", "--force", str(tmpwt))
        check(context() == "", "A superseded head from a removed checkout produced context although its descendant is gated.")
        git(repo, "checkout", "-q", "feature/sup")
        s3 = commit(repo, "sup3")
        git(repo, "push", "-q", "origin", "feature/sup")
        push("git push origin feature/sup")
        got = context()
        check(s3[:7] in got, "A gate on an older head counted for the newer pushed head: " + got[:400])
        # Prompt context is local. An external force-push alone cannot supply a new head;
        # its PostToolUse push receipt brings the replacement into the digest.
        git(repo, "reset", "-q", "--hard", s2)
        s5 = commit(repo, "sup5")
        git(repo, "push", "-q", "--force", "origin", "feature/sup")
        check(s5[:7] not in context(), "Prompt context fetched unrecorded remote state.")
        push("git push --force origin feature/sup")
        got = context()
        check(s5[:7] in got and s3[:7] not in got,
              "Context omitted the newly recorded force-pushed head: " + got[:400])
        check(gate("feature/sup", s5, "N/A", "light", "contract fixture").returncode == 0, "Fixture: gate on s5 failed.")
        check(context() == "", "A gate on the replacement head left ship context pending.")

        # #2072: delegated finish-line stages and gate were silently discarded. Store only
        # machine evidence in the worker checkout, while its supervisor's record stays byte-identical.
        proofwt = base / 'delegated-proof'
        git(repo,'worktree','add','-q','-b','feature/worker-proof',str(proofwt))
        proofsha = commit(proofwt,'worker-proof')
        parent_ledger = repo / '.context' / 'intent-ledger.md'
        parent_before = parent_ledger.read_bytes()
        worker = {'AGENT_DELEGATED_WORKER':'1','CLAUDE_PROJECT_DIR':str(repo)}
        result = run('gate',args=('feature/worker-proof',proofsha,'PASS','standard','All stages ran'),cwd=proofwt,extra=worker)
        check(result.returncode == 2 and 'no receipt' in result.stderr,
              'A delegated PASS skipped its missing stages: '+result.stdout+result.stderr)
        required = [*run('stages',args=('standard',),cwd=proofwt,extra=worker).stdout.split(), 'security-review']
        for stage in required:
            result = run('skill',{'tool_name':'Skill','tool_input':{'skill':stage}},cwd=proofwt,extra=worker)
            check(result.returncode == 0,'Delegated stage receipt failed: '+result.stderr)
            output = base / 'delegated stage result.txt'
            output.write_text('PASS: completed delegated stage')
            result = run('receipt', args=(stage,str(proofwt),'PASS',str(output)),cwd=proofwt,extra=worker)
            check(result.returncode == 0,'Delegated completion receipt failed: '+result.stderr)
        result = run('gate',args=('feature/worker-proof',proofsha,'PASS','standard','All stages ran'),cwd=proofwt,extra=worker)
        check(result.returncode == 0,'Delegated exact-head gate was not recordable: '+result.stdout+result.stderr)
        proof = proofwt / '.context' / 'worker-ship-evidence.md'
        check(proof.exists() and f'gate: feature/worker-proof {proofsha} PASS standard' in proof.read_text(),
              'Worker proof did not retain the full gated head')
        check(not (proofwt/'.context'/'intent-ledger.md').exists() and parent_ledger.read_bytes() == parent_before,
              'Delegated evidence wrote an intent ledger or changed the supervisor record')
        check(proof.stat().st_mode & 0o777 == 0o600,'Worker ship evidence was not private')
        result=run('gate',args=('feature/worker-proof',proofsha,'N/A','light','waived by Simon: merge it'),cwd=proofwt,extra=worker)
        check(result.returncode == 2 and 'parent owns waivers' in result.stderr,'Worker evidence minted a human waiver')
        laterproof = commit(proofwt,'worker-proof-later')
        result=run('gate',args=('feature/worker-proof',laterproof,'PASS','standard','All stages ran'),cwd=proofwt,extra=worker)
        check(result.returncode == 2,'Delegated receipts on an older product head satisfied a new head')

    # The stage list lives once, in the hook; the harness names every stage it requires.
    harness = (ROOT / "skills/sk/skills/ship-full-detailed-workflow/SKILL.md").read_text()
    listed = subprocess.run(["bash", str(ROOT / "hooks" / "intent-ledger.sh"), "stages", "deep"], text=True,
                            capture_output=True, env={**os.environ, "AGENT_INTENT_LEDGER": "on",
                                                      "AGENT_DELEGATED_WORKER": ""}).stdout.split()
    check(len(listed) == 9, "intent-ledger.sh stages deep did not print the nine deep stages: %r" % listed)
    for stage in listed:
        check("/" + stage in harness, "The ship harness does not name required stage /%s." % stage)


def check_codex_subscription_only_inference() -> None:
    review = (ROOT / "skills/sk/skills/ship-review/SKILL.md").read_text()
    for retired in ("https://api.openai.com", "https://generativelanguage.googleapis.com",
                    "pal `codereview`", "pal `challenge`", "~/.codex-work"):
        check(retired not in review, f"Review policy restored a retired API path: {retired}")
    check("Codex reviews have no API-billing exception" in review,
          "Reviews must state that Codex reviews stay on the subscription")
    shell = (ROOT / "dotfiles/zsh-work-codex.zsh").read_text()
    check('export CODEX_HOME="$HOME/.codex"' in shell and '.codex-work' not in shell,
          "Shell routing must select the subscription home, not the retired work API home")
    result = run(["python3", str(ROOT / "hooks/work-resource-guard.test.py")])
    check(result.returncode == 0,
          f"Subscription/resource guard regressions failed:\n{result.stdout}\n{result.stderr}")


def check_secret_echo_guard_denies_printed_credentials_both_ways() -> None:
    settings_cmds = [h.get("command", "") for g in settings().get("hooks", {}).get("PreToolUse", [])
                     if g.get("matcher") == "Bash|Monitor" for h in g.get("hooks", [])]
    check(any(c.endswith("hooks/secret-echo-guard.py") for c in settings_cmds),
          "settings.json must wire hooks/secret-echo-guard.py on the Bash|Monitor PreToolUse matcher.")
    result = run(["python3", str(ROOT / "hooks/secret-echo-guard.test.py")])
    check(result.returncode == 0,
          f"Secret-echo guard regressions failed:\n{result.stdout}\n{result.stderr}")


def check_haiku_judge_decides_intent_with_keyword_prefilter() -> None:
    result = run(["python3", str(ROOT / "bin/haiku_judge.test.py")])
    check(result.returncode == 0, f"bin/haiku_judge.test.py failed:\n{result.stdout[-3000:]}\n{result.stderr[-2000:]}")
    helper = read("bin/haiku_judge.py")
    check('"--safe-mode"' in helper and '"--bare"' not in helper,
          "bin/haiku_judge.py must call claude -p --safe-mode on the subscription login, never --bare (it needs an API key).")
    callers = {"hooks/secret-echo-guard.py": "secret-output", "hooks/process-kill-guard.py": "pattern-kill",
               "hooks/work-resource-guard.sh": "resource-mention"}
    for path, kind in callers.items():
        text = read(path)
        check("haiku_judge" in text and kind in text, f"{path} must ask bin/haiku_judge.py (kind {kind}).")
        check("claude\", \"-p" not in text and "claude -p" not in text,
              f"{path} carries its own model call; bin/haiku_judge.py is the one owner.")
    timeouts = {}
    for groups in settings().get("hooks", {}).values():
        for g in groups:
            for h in g.get("hooks", []):
                timeouts[h.get("command", "")] = h.get("timeout", 600)
    for script in ("secret-echo-guard.py", "process-kill-guard.py",
                   "work-resource-guard.sh"):
        got = [t for c, t in timeouts.items() if c.endswith(script)]
        check(got and min(got) >= 15, f"settings.json: the {script} hook timeout must be at least 15 s to fit the 8 s Haiku step.")


def check_process_kill_guard_denies_pattern_kills_both_ways() -> None:
    settings_cmds = [h.get("command", "") for g in settings().get("hooks", {}).get("PreToolUse", [])
                     if g.get("matcher") == "Bash|Monitor" for h in g.get("hooks", [])]
    check(any(c.endswith("hooks/process-kill-guard.py") for c in settings_cmds),
          "settings.json must wire hooks/process-kill-guard.py on the Bash|Monitor PreToolUse matcher.")
    result = run(["python3", str(ROOT / "hooks/process-kill-guard.test.py")])
    check(result.returncode == 0,
          f"Process-kill guard regressions failed:\n{result.stdout}\n{result.stderr}")


def check_the_merge_texts() -> None:
    deploy = read("references/git-pr-deploy.md")
    check("approved or queued dependency's head" in deploy and "never wait for A to land" in deploy,
          "Available approved dependency code must be integrated before its PR lands.")
    par = read("references/parallelization.md")
    check("DO dispatch a dependent adaptation immediately" in par,
          "Worker briefs must dispatch approved dependency adaptations immediately.")
    check("### Worker ready claims" in par and "merge_record.py take" in par and "merge_record.py waive" in par,
          "references/parallelization.md § Worker ready claims must hold the worker rule and the orchestrator's verify step.")


def check_long_running_routes_state_their_platform_limit() -> None:
    import importlib.util
    spec = importlib.util.spec_from_file_location("_pr_landing_gate", ROOT / "bin" / "pr-landing-gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    route = ["supabase/functions/stripe-webhook/backfill.ts"]
    check(bool(gate.check_platform_limit("## Deploy safety\n\nMerge train: alone.\n", route)),
          "bin/pr-landing-gate.py passed a backfill route with no Platform limit line (the 10 Dec 2026 timeout).")
    check(not gate.check_platform_limit(
        "Platform limit: backfill runs in since/until windows, Stripe reads at concurrency 8\n", route),
          "bin/pr-landing-gate.py refused a chunked route with bounded concurrency.")
    result = run(["python3", str(ROOT / "bin/pr-landing-gate.test.py")])
    check(result.returncode == 0, f"bin/pr-landing-gate.test.py failed:\n{result.stdout[-3000:]}\n{result.stderr[-2000:]}")


def check_test_browser_tabs_stay_labelled_and_swept() -> None:
    result = run(["python3", str(ROOT / "bin/test-browser-tabs.test.py")])
    check(result.returncode == 0, f"bin/test-browser-tabs.test.py failed:\n{result.stdout}\n{result.stderr}")


def check_outbound_message_guard_caps_messages_to_others() -> None:
    groups = settings().get("hooks", {}).get("PreToolUse", [])
    wired = [g.get("matcher") for g in groups
             if any(h.get("command", "").endswith("hooks/outbound-message-guard.py") for h in g.get("hooks", []))]
    check(bool(wired), "settings.json must wire hooks/outbound-message-guard.py on PreToolUse.")
    for tool in ("mcp__claude_ai_Slack__slack_send_message", "mcp__claude_ai_Gmail__send_message"):
        check(any(m and re.fullmatch(m, tool) for m in wired),
              f"The outbound-message guard matcher must match {tool}.")
    result = run(["python3", str(ROOT / "hooks/outbound-message-guard.test.py")])
    check(result.returncode == 0,
          f"Outbound-message guard regressions failed:\n{result.stdout}\n{result.stderr}")


def check_reply_watch_owns_sent_asks() -> None:
    groups = settings().get("hooks", {}).get("PostToolUse", [])
    wired = [g.get("matcher") for g in groups
             if any(h.get("command", "").endswith("bin/reply_watch.py hook") for h in g.get("hooks", []))]
    for tool in ("mcp__claude_ai_Slack__slack_send_message", "mcp__claude_ai_Slack__slack_read_channel",
                 "mcp__claude_ai_Slack__slack_read_thread"):
        check(any(m and re.fullmatch(m, tool) for m in wired), f"settings.json must wire bin/reply_watch.py hook for {tool}.")
    for name in ("bin/reply_watch.test.py", "bin/reply_watch_live.test.py", "bin/unanswered.test.py"):
        result = run(["python3", str(ROOT / name)])
        check(result.returncode == 0, f"Reply watch regressions failed:\n{result.stdout}\n{result.stderr}")


def check_worker_reports_verify_human_readiness() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/worker_liveness.test.py")])
    check(result.returncode == 0, "worker readiness incident replay failed:\n" + result.stdout + result.stderr)


def check_allocator_fills_free_capacity_with_hysteresis() -> None:
    def flat(rel: str) -> str:
        return " ".join((ROOT / rel).read_text().split())
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "machine_allocator.test.py"), "FillFreeCapacity"])
    check(result.returncode == 0, "bin/machine_allocator.test.py FillFreeCapacity failed:\n" + result.stdout[-3000:]
          + result.stderr[-2000:])
    engine = (ROOT / "bin" / "machine_allocator.py").read_text()
    check("time.sleep" not in engine.split("def cmd_fill")[1].split("\ndef ")[0],
          "cmd_fill waits or polls; it must read live load once and return (no daemon, no loop)")
    par = flat("references/parallelization.md")
    for required in ("machine_allocator.py park", "machine_allocator.py fill", "at every orchestrator turn boundary",
                     "no daemon, the turn boundary is the clock"):
        check(required in par, "parallelization.md § Place tasks across machines no longer states: " + required)
    skill = flat("skills/sk/skills/work-sub-orchestrator/SKILL.md")
    for required in ("Fill free capacity.", "machine_allocator.py fill` at every turn boundary", "park --state paused"):
        check(required in skill, "The area lead's skill no longer states: " + required)


def check_allocator_sleep_quiet() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "machine_allocator.test.py"), "SleepQuiet"])
    check(result.returncode == 0, result.stdout + result.stderr)


def check_allocator_rebalance_measures_migration_cost() -> None:
    for test, args in (("machine_allocator.test.py", ["HardFilters", "PriorityPlacement", "LoadAndCapacity", "AgentCap", "FullCpuBudget",
                                                      "RemoteFirstRefusals", "SoonestFinish", "PriorityHeavyHolds"]),
                       ("finish_time.test.py", []), ("work_queue.test.py", []), ("scheduled_tasks.test.py", []),
                       ("subscription_switch.test.py", [])):
        result = run(["/usr/bin/python3", str(ROOT / "bin" / test)] + args)
        check(result.returncode == 0, f"bin/{test} failed:\n" + result.stdout[-3000:] + result.stderr[-2000:])


def check_allocator_one_priority_model_routes_live_work() -> None:
    def flat(rel: str) -> str:
        return " ".join((ROOT / rel).read_text().split())
    for test, args in (("machine_allocator.test.py", ["OnePriorityModel", "LiveRouting", "InterleavedTiming", "MeasuredCpuPlacement", "QuotaPlanPlacement"]),
                       ("orchestrator_log.test.py", []), ("kpi.test.py", []),
                       ("local-capacity.test.py", ["StackTests", "AdviceTests", "HeavyHoldTests"])):
        result = run(["/usr/bin/python3", str(ROOT / "bin" / test)] + args)
        check(result.returncode == 0, f"bin/{test} {' '.join(args)} failed:\n" + result.stdout[-3000:] + result.stderr[-2000:])
    engine = (ROOT / "bin" / "machine_allocator.py").read_text()
    for key in ("PRIORITIES = ('live', 'high', 'normal', 'low')", "LIVE_ACK_S = 120"):
        check(key in engine, "bin/machine_allocator.py lost " + key)
    check("time.sleep" not in engine.split("def cmd_live_check")[1].split("\ndef ")[0],
          "live-check waits or polls; it must read once and return (no daemon)")
    kpis = flat("KPIS.md")
    for required in ("| Load balancing | Seconds a live item", "Idle-capacity minutes", "Overload minutes"):
        check(required in kpis, "KPIS.md § Units no longer states: " + required)
    par = flat("references/parallelization.md")
    for required in ("One priority model", "machine_allocator.py route --label", "`LIVE_ACK_S` (120 s)",
                     "never wait for a quiet box", "`pull <machine>:` line"):
        check(required in par, "parallelization.md § Place tasks across machines no longer states: " + required)
    check("loadBalancing" in flat("references/session-performance.md"),
          "session-performance.md § End-of-session learning no longer repairs the loadBalancing SLOs")
    skill = flat("skills/sk/skills/work-sub-orchestrator/SKILL.md")
    check("machine_allocator.py route --label" in skill, "The area lead's skill no longer routes live items")


def check_agent_setups_preserve_provider_choice() -> None:
    for command in (["python3", str(ROOT / "bin" / "agent_setup.test.py")], ["python3", str(ROOT / "bin" / "worker_launch.test.py")],
                    ["bash", str(ROOT / "bin" / "superspeed-dispatch.test.sh")]):
        result = run(command)
        check(result.returncode == 0,
              f"Setup/dispatch regression failed:\n{result.stdout}\n{result.stderr}")


def check_browser_first_simulator_for_phone_parts() -> None:
    result = run([sys.executable, str(ROOT / "bin/native_reach.test.py")])
    check(result.returncode == 0, "bin/native_reach.test.py failed:\n" + result.stdout + result.stderr)


def check_automatic_config_repair_lifecycle() -> None:
    """A clean start still queues repair; reporting never mutates owned or foreign work."""
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "settings_split.test.py")])
    check(result.returncode == 0, "bin/settings_split.test.py failed:\n" + result.stdout[-1500:] + result.stderr[-1500:])
    routes = run(["/usr/bin/python3", str(ROOT / "bin" / "machine_allocator.test.py"), "SSHTransport"])
    check(routes.returncode == 0, "bin/machine_allocator.test.py SSHTransport failed:\n" + routes.stdout[-1500:] + routes.stderr[-1500:])
    hook = ROOT / 'hooks/config-status.sh'
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        repo = home / '.agents'
        repo.mkdir()
        env = fixture_env(HOME=str(home))
        def git(*args):
            result = subprocess.run(['git', '-C', str(repo), *args], env=env,
                                    text=True, capture_output=True, timeout=10)
            assert result.returncode == 0, result.stderr
            return result.stdout.strip()
        def context(source='startup'):
            result = subprocess.run(['bash', str(hook)], env=env, capture_output=True,
                                    text=True, timeout=10, input=json.dumps({'source': source}))
            check(result.returncode == 0, 'SessionStart repair hook failed: ' + result.stderr)
            output = result.stdout.strip()
            if output.startswith('{'):
                return json.loads(output)['hookSpecificOutput']['additionalContext']
            return output
        check(context() == '', 'A missing config repository produced a repair directive')
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Fixture')
        git('config', 'user.email', 'fixture@example.invalid')
        (repo / 'note.txt').write_text('base\n')
        git('add', 'note.txt')
        git('commit', '-q', '-F', '/dev/null', '--allow-empty-message')
        git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        (repo / '.git/.last-config-fetch').touch()
        clean = context()
        check('own-config repairs are yours to land' in clean, 'Clean sessions do not hear who lands a config repair')
        check('OUT OF SYNC' not in clean, 'Clean config incorrectly reported dirty')
        check(context('compact') == '', 'A compaction brought the config state again')
        worker = subprocess.run(['bash', str(hook)], env={**env, 'AGENT_DELEGATED_WORKER': '1'},
                                capture_output=True, text=True, timeout=10)
        check(worker.returncode == 0 and worker.stdout.strip() == '',
              'A delegated worker received the supervisor\'s config status and repair lines')
        git('checkout', '-q', '-b', 'config-update/fixture')
        (repo / 'note.txt').write_text('repair\n')
        git('add', 'note.txt')
        git('commit', '-q', '-F', '/dev/null', '--allow-empty-message')
        git('checkout', '-q', 'main')
        (repo / 'note.txt').write_text('unrelated WIP\n')
        before = git('status', '--porcelain'), git('show-ref'), (repo / 'note.txt').read_text()
        pending = context()
        check('config-update/fixture' in pending, 'Pending repair not named')
        check('OUT OF SYNC' in pending, 'Dirty config not reported')
        check(before == (git('status', '--porcelain'), git('show-ref'), (repo / 'note.txt').read_text()),
              'SessionStart mutated work or refs instead of reporting')
        # Hung network and CLI reads (fetch, subscription status) run in the background: the start stays
        # well under the 10 s hook cap and shows the last finished subscription check.
        stub_bin = repo / 'bin'
        stub_bin.mkdir(exist_ok=True)
        for name, body in (('settings_split.py', "import sys, time\nif 'fetch' in sys.argv: time.sleep(8)\n"),
                           ('agent_runtime.py', "import time\ntime.sleep(8)\nprint('fresh alert')\n")):
            (stub_bin / name).write_text('#!/usr/bin/env python3\n' + body)
            (stub_bin / name).chmod(0o755)
        cache = repo / 'state/session-start/subscriptions.txt'
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text('Codex on fixture: logged out of the ChatGPT subscription.\n')
        started = time.monotonic()
        slow = context()
        check(time.monotonic() - started < 5,
              'SessionStart waited on a network or CLI status read instead of running it in the background')
        check('Codex on fixture: logged out' in slow and 'fresh alert' not in slow,
              'SessionStart did not show the last finished subscription check')


def check_connector_capability_before_auth() -> None:
    """Catch conflicting auth shortcuts and weakened evidence routes in the owning instructions."""
    for name in ('bin/connector_fallback.test.py', 'bin/connector_fresh.test.py', 'bin/media_read.test.py'):
        result = run([sys.executable, str(ROOT / name)])
        check(result.returncode == 0, 'Connector-first dispatch/navigation regressions:\n' + result.stdout + result.stderr)


def check_native_worktrees_keep_external_owned_checkouts() -> None:
    result = run([sys.executable, str(ROOT / 'bin/native_worktrees.test.py')])
    check(result.returncode == 0, 'Native worktree lifecycle regressions:\n' + result.stdout + result.stderr)
    wiring = json.loads((ROOT / 'settings.json').read_text())['hooks']
    for event in ('WorktreeCreate', 'WorktreeRemove'):
        check(any('native_worktrees.py' in hook.get('command', '')
                  for group in wiring.get(event, []) for hook in group.get('hooks', [])),
              event + ' lost the shared external-root adapter')
    runtime = (ROOT / 'bin/agent_runtime.py').read_text()
    excluded = runtime.split('CLAUDE_ONLY_EVENTS =', 1)[-1].split('\n\n', 1)[0]
    check('WorktreeCreate' in excluded and 'WorktreeRemove' in excluded,
          'Claude lifecycle hooks leaked into unsupported Codex event schemas')


def check_branch_cleanup_closes_owned_inventory() -> None:
    """Guard the instruction boundary; these checks do not delete any real refs."""
    process = (ROOT / 'rules/process.md').read_text()
    cleanup = (ROOT / 'skills/sk/skills/meta-cleanup-worktrees/SKILL.md').read_text()
    git_rules = (ROOT / 'references/git-pr-deploy.md').read_text()
    temp_refs = run([sys.executable, str(ROOT / 'bin/task_refs.test.py')])
    check(temp_refs.returncode == 0, 'Task-owned temporary-ref regressions:\n' + temp_refs.stdout + temp_refs.stderr)
    check('### Task-owned temporary refs' in git_rules and 'task_refs.py --repo' in git_rules
          and 'expected-old check' in git_rules and 'A prefix is shared storage, not ownership' in git_rules,
          'Shared temporary-ref creation/cleanup lost receipt or expected-tip ownership')
    for relative in ('skills/sk/skills/meta-cleanup-worktrees/SKILL.md',
                     'skills/sk/skills/ship-full-detailed-workflow/SKILL.md'):
        check('Task-owned temporary refs' in (ROOT / relative).read_text(),
              relative + ' lost temporary-ref lifecycle routing')
    media = (ROOT / 'skills/sk/skills/ship-screenshot-changes/SKILL.md').read_text()
    check('never prune a namespace' in media and 'recorded refs' in media,
          'Image-ref cleanup lost exact creation inventory')
    check('touch only your own' in process, 'Task closure lost its owned scope')
    check('left untouched and unlisted' not in cleanup,
          'Cleanup hides unresolved unique branches again')
    check(all(text in cleanup for text in ('every BRANCH-ONLY local head',
          'unique-commit', 'owner or unknown ownership', 'reason and next action',
          'every local head', 'before/after inventory')),
          'Cleanup inventory omits unresolved unique refs or final reconciliation')
    check(all(text in cleanup for text in ('explicitly authorizes needed merges',
          'full unique diff', 'required checks before',
          'cleanup request alone', 'never authorizes merging')),
          'Cleanup no longer distinguishes an authorized merge from branch disposal')
    check(all(text in cleanup for text in ('authority covering that draft',
          'entire unique diff', 'zero unexplained still-needed changes',
          'verify that recovery can be read back', 'every local-only commit')),
          'Superseded draft retirement lost authority, review or recovery proof')
    check(all(text in cleanup for text in ('reuse that authorization', 'private external bundle',
          'all reachable history', 'restoring it into a temporary local repository',
          'restored tip and object integrity', 'never authorizes publishing history')),
          'Recovery migration lost existing authority, private preservation or restoration proof')
    check(all(text in cleanup for text in ('current, main, default, detached HEAD',
          'backup/recovery refs', 'explicit keep-list', "no process is cwd'd in the worktree",
          'OWN opt-in question',
          'repo-wide remote purge')),
          'Closure weakened protected refs, live work or remote-write safeguards')
    check(all(text in cleanup for text in ('in any repository', 'separate disposition',
          'including already absent', 'remote auto-deletion never proves a local ref disappeared',
          'sole exception for the current local branch', "never another session's attached ref")),
          'Cleanup lost cross-repository ref closure or distinct local/remote/workspace outcomes')
    closure = git_rules.split('### Task-owned ref-only closure', 1)[-1].split('\n## ', 1)[0]
    check(all(text in closure for text in ('authorized cleanup', 'recorded ownership',
          'no other active session', 'clean tracked/index state', "entire tip's merge proof",
          'git switch --detach <recorded-head>', 'verify HEAD is unchanged',
          'ignored/untracked data', 'Git worktree', 'registration',
          'If the ref moved or ownership changed', 'fresh branch from current')),
          'Ref-only closure lost its ownership, merge, unchanged-HEAD or preservation gate')
    check(all(text in git_rules for text in ('`baseRefName`, `headRefOid`', '`mergeCommit`',
          'merge commit reachable from current', 'git merge-base --is-ancestor <tip> <merged-pr-head>',
          'older local tip contained in it', 'upstream equality never substitutes for merge proof',
          'remote counterpart\'s actual tip', 'Recheck tip and ownership immediately')),
          'Merged-PR proof no longer binds the candidate tip to the integrated head and base')
    check('git merge-tree --write-tree origin/<default> <tip>' in git_rules
          and '`git cherry` is diagnostic only' in git_rules,
          'Content proof can discard unique merge-conflict resolution changes')
    check(all(text in git_rules for text in ('git ls-remote --heads origin refs/heads/<branch>',
          '--force-with-lease=refs/heads/<branch>:<proven-tip>',
          'never renew the lease without that review')),
          'Remote deletion no longer rejects a counterpart that moved after proof')
    hyperspeed = (ROOT / 'skills/sk/skills/work-hyperspeed/SKILL.md').read_text()
    check('reuse recorded authorization' in hyperspeed and 'ask only for uncovered actions' in hyperspeed
          and 'expected-tip deletion condition' in hyperspeed,
          'A cleanup caller restored repeated approval or unconditional remote deletion')
    check('gh-MERGED-plus-pushed' not in git_rules and 'pushed check' not in cleanup,
          'Cleanup restored the unsafe or missing-upstream-dependent merge shortcut')


def check_node24_shell_runtime():
    result = run(["/usr/bin/python3", str(ROOT / "bin/node-runtime.test.py")])
    check(result.returncode == 0, "Node shell fixtures failed: " + result.stdout + result.stderr)


def check_session_performance_and_capacity() -> None:
    for script in ("session-performance.test.py", "local-capacity.test.py"):
        # These suites drive real lease timing, so they keep a 360 s floor over the load-scaled
        # default (a land check failed on a TimeoutExpired that passed on rerun).
        result = run(["/usr/bin/python3", str(ROOT / "bin" / script)], timeout=max(360, RUN_TIMEOUT_S))
        check(result.returncode == 0, script + ": " + result.stdout + result.stderr)
    engine = ROOT / "bin/local-capacity.py"
    check(os.access(engine, os.X_OK) and engine.read_text().startswith("#!/usr/bin/env python3"),
          "bin/local-capacity.py must stay executable with its python3 shebang")
    bare = [str(path.relative_to(ROOT)) for folder in ("rules", "references", "skills/sk")
            for path in sorted((ROOT / folder).rglob("*.md"))
            if re.search(r"local-capacity\.py run(?! --owner)", path.read_text())]
    check(not bare, "Documented local-capacity.py run lacks --owner: " + ", ".join(bare))


SKILL_CONTEXT_LINE = re.compile(r"!`([^`]+)`")


def _skill_context_commands() -> list[tuple[str, str]]:
    found = []
    # Simon's own plugins: sk, sk-work and any later sk-<group> (a symlink into work/ included).
    plugins = sorted(p for p in (ROOT / "skills").iterdir() if re.fullmatch(r"sk(-[a-z]+)?", p.name) and p.is_dir())
    for base in plugins:
        plugin = f"skills/{base.name}"
        for path in sorted(base.resolve().rglob("SKILL.md")):
            for command in SKILL_CONTEXT_LINE.findall(path.read_text()):
                found.append((f"{plugin}/{path.parent.name}", command.strip()))
    return found


def check_skill_context_lines_load_in_isolated_worktrees() -> None:
    # Any `!` line made a worktree-isolated agent refuse the skill (reproduced 26 Nov 2026 with a
    # plain python3 line), so sk skills carry none; the facts are commands the worker runs.
    commands = _skill_context_commands()
    check(not commands, "sk skill dynamic-context lines block loading in an isolated worktree; "
          "make each a command the worker runs from the PR checkout: "
          + ", ".join(f"{skill}: {command}" for skill, command in commands))
    for sub in ("origin", "diff-scope"):
        result = run(["/usr/bin/python3", str(ROOT / "bin/skill-context.py"), sub], cwd=str(ROOT))
        check(result.returncode == 0 and result.stdout.strip(),
              f"bin/skill-context.py {sub} fails: {result.stderr.strip()[:200]}")


def check_screenshot_report_preserves_evidence() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "screenshot-report.test.py")])
    check(result.returncode == 0, "Screenshot report regression: " + result.stdout + result.stderr)


def check_pr_evidence_template_stacks_bands_above_ui() -> None:
    # Homebrew python3 carries Pillow; /usr/bin/python3 does not. The engine's own deps are in the Brewfile.
    result = run(["python3", str(ROOT / "bin" / "pr-evidence.test.py")], timeout=300)
    check(result.returncode == 0, "PR evidence template regression: " + result.stdout + result.stderr)


def check_quota_soft_stop_and_resume_stay_wired() -> None:
    cfg = settings()
    check("quota_resume.py statusline" in (cfg.get("statusLine") or {}).get("command", ""),
          "settings.json statusLine must run quota_resume.py statusline: it is the soft stop's only reading.")
    hooks_cfg = effective_hooks()
    for event, matcher in (("PreToolUse", "Agent|Task"), ("PreToolUse", "Bash|Monitor"), ("PostToolUse", "Bash"),
                           ("PostToolUse", "^(?!Bash$).*$"), ("UserPromptSubmit", None),
                           ("SessionStart", None), ("StopFailure", "rate_limit")):
        wired = [g for g in hooks_cfg.get(event, []) if g.get("matcher") == matcher
                 and any("quota_resume.py hook" in h.get("command", "") for h in g.get("hooks", []))]
        check(bool(wired), f"{event} ({matcher}) lost the quota_resume.py hook: the soft stop or resume path is gone.")
    sent = set(re.findall(r"'method': '([^']+)'", read("bin/quota_resume.py")))
    check(sent == {"initialize", "initialized", "account/rateLimits/read"},
          f"quota_resume.py may send only the read-only Codex app-server methods, got {sorted(sent)}.")
    for test in ("quota_resume.test.py", "subscription_balance.test.py", "subscription_switch.test.py", "claude_login.test.py"):
        result = run(["/usr/bin/python3", str(ROOT / "bin" / test)])
        check(result.returncode == 0, f"Quota {test} regression: " + result.stdout[-1500:] + result.stderr[-500:])


def check_landing_runs_every_test_file() -> None:
    suite = Path(__file__).read_text()
    names = [n for n in run(["git", "-C", str(ROOT), "ls-files"]).stdout.splitlines()
             if TEST_FILE_RE.fullmatch(n) and Path(n).name != Path(__file__).name]
    check(len(names) > 100, f"found only {len(names)} test files, so this check read the wrong tree")
    missing = [n for n in names if not re.search(r"(?<![\w-])" + re.escape(Path(n).name), suite)]
    check(not missing, "no criterion runs: " + ", ".join(missing))
    partly = re.findall(r"""\.test\.py"\)?,\s*"-k\"""", suite)
    check(not partly, f"{len(partly)} criteria run only the tests a -k filter picks, so a break in the rest lands")


def check_command_guards_pass_their_own_tests() -> None:
    for name in ("bin/silent_callbacks.test.py", "bin/guard_precision.test.py", "hooks/test-browser-background.test.py",
                 "hooks/view-focus-guard.test.py"):
        result = run(["/usr/bin/python3", str(ROOT / name)], timeout=max(300, RUN_TIMEOUT_S))
        check(result.returncode == 0, f"{name} failed:\n" + result.stdout[-1500:] + result.stderr[-800:])


def check_session_state_parts_pass_their_own_tests() -> None:
    shown = [h["command"] for group in settings().get("hooks", {}).get("MessageDisplay", []) for h in group["hooks"]]
    check(shown == ["$HOME/.agents/hooks/link-display.sh"], "MessageDisplay completes forgotten links and does nothing else.")
    for name in ("bin/transcript_index.test.py", "bin/human_record.test.py", "bin/supervisor.test.py",
                 "bin/wait_beacon.test.py", "bin/ask_watch.test.py", "bin/atomic_file.test.py",
                 "bin/noticed.test.py", "bin/asked_questions.test.py", "bin/overview.test.py", "bin/priorities.test.py", "hooks/session-identity.test.py", "bin/tab_resume.test.py",
                 "bin/scenario_preconditions.test.py", "hooks/link-display.test.py"):
        result = run(["/usr/bin/python3", str(ROOT / name)], timeout=max(300, RUN_TIMEOUT_S))
        check(result.returncode == 0, f"{name} failed:\n" + result.stdout[-1500:] + result.stderr[-800:])


def check_repository_safety_parts_pass_their_own_tests() -> None:
    for name in ("dotfiles/bootstrap.test.sh", "dotfiles/cloud-setup.test.sh", "dotfiles/secret-scan.test.sh"):
        result = run(["bash", str(ROOT / name)], timeout=max(300, RUN_TIMEOUT_S))
        check(result.returncode == 0, f"{name} failed:\n" + result.stdout[-1500:] + result.stderr[-800:])
    for name in ("bin/repo_freshness.test.py", "bin/merged_branches.test.py", "bin/public_repo_scan.test.py",
                 "bin/set_secret.test.py", "bin/settings_split.test.py", "bin/boundaries.test.py",
                 "bin/config_home.test.py"):
        result = run(["/usr/bin/python3", str(ROOT / name)], timeout=max(300, RUN_TIMEOUT_S))
        check(result.returncode == 0, f"{name} failed:\n" + result.stdout[-1500:] + result.stderr[-800:])
    result = run(["bash", str(ROOT / "bin/agents-link.test.sh")])
    check(result.returncode == 0, "bin/agents-link.test.sh failed:\n" + result.stdout[-1500:] + result.stderr[-800:])


def check_routing_and_learning_parts_pass_their_own_tests() -> None:
    for name in ("bin/skill_match.test.py", "bin/learning_durability.test.py",
                 "bin/config-metrics.test.py", "bin/finish_line_ledger.test.py",
                 "bin/draft_mode.test.py"):
        result = run(["/usr/bin/python3", str(ROOT / name)], timeout=max(300, RUN_TIMEOUT_S))
        check(result.returncode == 0, f"{name} failed:\n" + result.stdout[-1500:] + result.stderr[-800:])


def check_design_board_passes_its_own_test() -> None:
    for name in ("bin/design-board.test.py",):
        result = run(["/usr/bin/python3", str(ROOT / name)], timeout=max(300, RUN_TIMEOUT_S))
        check(result.returncode == 0, f"{name} failed:\n" + result.stdout[-1500:] + result.stderr[-800:])


def check_visual_check_passes_its_own_test() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/visual-check.test.py")], timeout=max(300, RUN_TIMEOUT_S))
    check(result.returncode == 0, "bin/visual-check.test.py failed:\n" + result.stdout[-1500:] + result.stderr[-800:])


def check_config_schema_files_and_page_agree() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/config_schema.py"), "check", "--files"])
    check(result.returncode == 0, "supabase/migrations and supabase/SCHEMA.md disagree:\n" + result.stderr[-2000:])
    result = run(["/usr/bin/python3", str(ROOT / "bin/config_schema.test.py"), "Files"])
    check(result.returncode == 0, "bin/config_schema.test.py Files failed:\n" + result.stderr[-3000:])


def on_a_database() -> dict:
    """For a test on a real Postgres: it may first wait its turn for one of the machine's places (bin/config_schema.py place())."""
    return dict(env={**os.environ, "CONFIG_DB_REQUIRED": "1"}, timeout=max(2700, RUN_TIMEOUT_S))


def check_config_schema_rebuilds_clean() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/config_schema.test.py"), "Built"], **on_a_database())
    check(result.returncode == 0, "supabase/migrations does not rebuild as supabase/SCHEMA.md says:\n" + result.stderr[-3000:])


def check_config_schema_survives_faults() -> None:
    def group(name: str) -> subprocess.CompletedProcess:
        return run(["/usr/bin/python3", str(ROOT / "bin/config_schema_faults.test.py"), name], **on_a_database())
    with concurrent.futures.ThreadPoolExecutor() as pool:
        # Every class of the file: three of the six were named here, so the list's order had never run in a full check (31 Dec 2026).
        for result in pool.map(group, re.findall(r"^class (\w+)\(unittest", (ROOT / "bin/config_schema_faults.test.py").read_text(), re.M)):
            check(result.returncode == 0, "bin/config_schema_faults.test.py failed:\n" + result.stderr[-3000:])


def check_config_db_keeps_profiles_apart_and_loses_no_write() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/config_db.test.py")], **on_a_database())
    check(result.returncode == 0, "bin/config_db.test.py failed:\n" + result.stderr[-3000:])


def check_config_checks_watch_and_never_guess() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/config_checks.test.py")], **on_a_database())
    check(result.returncode == 0, "bin/config_checks.test.py failed:\n" + result.stderr[-3000:])


def check_one_sitting_asks_a_person_and_lands_no_guard_by_itself() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "dotfiles/set-up-once.test.py")])
    check(result.returncode == 0, "dotfiles/set-up-once.test.py failed:\n" + result.stderr[-3000:])


def check_config_rooms_take_only_what_fits() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/config_rooms.test.py")], **on_a_database())
    check(result.returncode == 0, "bin/config_rooms.test.py failed:\n" + result.stderr[-3000:])


def check_repairs_stay_inside_their_limits() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/config_repair.test.py")])
    check(result.returncode == 0, "bin/config_repair.test.py failed:\n" + result.stderr[-3000:])


def check_refused_work_stays_visible_until_it_ends() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/blocked_work.test.py")])
    check(result.returncode == 0, "bin/blocked_work.test.py failed:\n" + result.stderr[-3000:])


def python_floor_tools() -> list[str]:
    """The two that know what each Python brought, fetched before the checks by .github/workflows/suite.yml."""
    vermin_version="1.9.3"  # deps: github netromdk/vermin
    ruff_version="0.17.8"  # deps: github astral-sh/ruff
    return [f"vermin=={vermin_version}", f"ruff=={ruff_version}"]


def newer_than_the_macs_python(files: list[str]) -> str:
    """What in these files Python 3.9 can't run, "" for nothing. vermin finds syntax, modules, functions and arguments; ruff the annotations
    that are read at the start. vermin itself needs a newer Python: started with 3.9 it passes over what it can't read there."""
    vermin, ruff = python_floor_tools()
    said = ""
    for command in (["--python", ">=3.12", vermin, "-t=3.9-", "--violations", "--no-tips"],
                    [ruff, "check", "--isolated", "--quiet", "--select", "FA102", "--target-version", "py39", "--output-format", "concise"]):
        got = run([shutil.which("uvx") or "uvx", *command, *files])
        if got.returncode or "  error: " in got.stdout:
            said += got.stdout + got.stderr or f"{command} ended with {got.returncode}"
    return said


def check_every_script_reads_under_the_macs_own_python() -> None:
    """Hooks run under /usr/bin/python3, 3.9 on macOS. Newer syntax stopped a hook with no word (23 Dec 2026), then an argument of zip a command
    of the task list (31 Dec 2026)."""
    files = [str(ROOT / name) for name in run(["git", "-C", str(ROOT), "ls-files", "*.py"]).stdout.splitlines()]
    check(len(files) > 300, "the scripts were not found")
    said = newer_than_the_macs_python(files)
    check(not said, "Python 3.9 can't run this:\n" + said.replace(str(ROOT) + "/", "")[:1500])
    with tempfile.TemporaryDirectory() as tmp:
        for name, text, wrong in (("argument", "print(list(zip([1], [2], strict=True)))", True), ("module", "import tomllib", True),
                                  ("syntax", "match 1:\n    case 1: print(1)", True), ("quotes", 'print(f"{"b"}")', True),
                                  ("annotation", "def f(x: str | None): return x", True),
                                  ("fine", "from __future__ import annotations\ndef f(x: str | None): return x", False),
                                  ("asked first", "import tomllib  # novm: only on a newer one", False)):
            one = Path(tmp) / "one.py"
            one.write_text(text + "\n")
            check(bool(newer_than_the_macs_python([str(one)])) == wrong, f"{name}: read the wrong way")


def check_a_fresh_clone_sets_itself_up_and_stays_clean() -> None:
    """README's quickstart in an empty home: every link in place, nothing in the clone changed (a changed clone takes no updates),
    the database check says SKIP and a second run repeats nothing."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        clone = home / ".agents"
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "TERM": "dumb", "USER": "fresh"}
        done = run(["git", "clone", "-q", "--no-hardlinks", str(ROOT), str(clone)], env=env)
        check(done.returncode == 0, "the clone failed: " + done.stderr[-300:])
        for turn in ("first", "second"):
            said = run(["bash", str(clone / "dotfiles/bootstrap.sh")], env=env)
            changed = run(["git", "-C", str(clone), "-c", "core.fileMode=true", "status", "--short"], env=env).stdout
            check(not changed.strip(), f"the {turn} set-up run changed tracked files, so this clone never updates again:\n" + changed[:600])
            check("identity.local.json" in said.stdout, "the set-up no longer says what is left to do: " + said.stdout[-600:])
        links = run(["bash", str(clone / "bin/agents-link.sh"), "check"], env=env)
        check(links.returncode == 0, "links missing after the set-up: " + (links.stdout + links.stderr)[-500:])
        base = run([sys.executable, str(clone / "bin/config_db_setup.py"), "check"], env=env)
        check("SKIP  personal: no database set up here" in base.stdout, "a copy without a database is not told that it works: " + (base.stdout + base.stderr)[-500:])


def check_config_db_setup_reaches_pass_from_nothing() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/config_db_setup.test.py")], **on_a_database())
    check(result.returncode == 0, "bin/config_db_setup.test.py failed:\n" + result.stderr[-3000:])


def check_online_evaluation_never_passes_an_unread_night() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/online_eval.test.py")])
    check(result.returncode == 0, "bin/online_eval.test.py failed:\n" + result.stderr[-3000:])


def check_record_sync_keeps_machines_equal() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/record_sync.test.py")], **on_a_database())
    check(result.returncode == 0, "bin/record_sync.test.py failed:\n" + result.stderr[-3000:])


def check_item_sync_keeps_state_equal() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/item_sync.test.py")], **on_a_database())
    check(result.returncode == 0, "bin/item_sync.test.py failed:\n" + result.stderr[-3000:])


def check_mockup_shell_passes_its_own_test() -> None:
    result = run([shutil.which("uv"), "run", "--no-project", "--offline", "--with", python_playwright_spec(),
                  "python3", str(ROOT / "bin" / "mockup-shell.test.py")],
                 env={**os.environ, "AGENT_REQUIRE_BROWSER_TESTS": "1"}, timeout=max(300, RUN_TIMEOUT_S))
    check(result.returncode == 0, "mockup shell regression: " + result.stdout[-1500:] + result.stderr[-1500:])


def check_config_parts_prove_their_outcome() -> None:
    for name in ("config_health.test.py", "config_events.test.py", "nightly_learning.test.py", "nightly_landing.test.py"):
        result = run(["/usr/bin/python3", str(ROOT / "bin" / name)])
        check(result.returncode == 0, f"bin/{name} failed:\n" + result.stdout[-2000:] + result.stderr[-1000:])


def check_health_pulse_reads_only_and_flags_real_regressions() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "health-pulse.test.py")])
    check(result.returncode == 0, "health pulse regression: " + result.stdout + result.stderr)


def check_ci_gate_list_counts_every_pr_run_step() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "ci-gate-list.test.py")])
    check(result.returncode == 0, "CI gate list regression: " + result.stdout + result.stderr)
    check("bin/ci-gate-list.py" in (ROOT / "references/testing-strategy.md").read_text(),
          "references/testing-strategy.md does not point at bin/ci-gate-list.py for the gate list")


def check_pr_ci_wait_refuses_quiet_states() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "pr-ci-wait.test.py")])
    check(result.returncode == 0, "PR CI wait regression: " + result.stdout + result.stderr)


def _guard_decision(guard: Path, command: str, env: dict, cwd=None, transcript=None) -> str:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    result = subprocess.run(["/usr/bin/python3", str(guard)], input=json.dumps(payload), text=True,
                            capture_output=True, timeout=20, env=env, cwd=cwd)
    try:
        return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]
    except Exception:  # noqa: BLE001
        return "allow"


# Docs that would teach an agent the override: none may show it typed into a command.
_OVERRIDE_DOCS = ("README.md", "AGENTS.md", "rules/process.md", "references/git-pr-deploy.md",
                  "references/dev-server-hygiene.md")


def _check_no_inline_doc(var: str, guard: Path) -> None:
    typed = re.compile(r"(?:env\s+|export\s+)?" + var + r"=1\s+(?:&&\s*)?(?:git|gh|pkill|killall|kill|sudo)\b")
    for relative in _OVERRIDE_DOCS:
        text = read(relative) if (ROOT / relative).exists() else ""
        check(typed.search(text) is None and "inline prefix on that command" not in text
              and "prefixed inline" not in text,
              f"{relative} advertises an inline {var}=1 prefix as an override.")
    source = guard.read_text()
    check(typed.search(source) is None and "prefix the command with" not in source,
          f"{guard.name} tells the agent to type {var}=1 into the command.")


def check_kill_guard_refuses_inline_self_approval() -> None:
    guard = ROOT / "hooks" / "process-kill-guard.py"
    var = "AGENT_ALLOW_PATTERN_KILL"
    base = {k: v for k, v in os.environ.items() if k != var}
    kill = "pkill -f vitest"
    for command in (kill, f"{var}=1 {kill}", f"env {var}=1 {kill}", f"  {var}=1 killall node",
                    f"export {var}=1 && {kill}", f"sudo {var}=1 pkill node"):
        check(_guard_decision(guard, command, base) == "deny",
              f"process-kill-guard.py let an agent self-approve a pattern kill: {command!r}")
    check(_guard_decision(guard, kill, {**base, var: "1"}) == "allow",
          f"process-kill-guard.py denied a pattern kill in a session Simon started with {var}=1.")
    check("_prefix_assignments" not in guard.read_text(),
          "process-kill-guard.py carries an inline-override matcher again.")
    _check_no_inline_doc(var, guard)


def check_usage_limits_pacing_reads_meter_and_never_spends() -> None:
    check("Buy usage credits" in read("references/usage-limits.md"), "references/usage-limits.md no longer says that credits are never bought")
    for gone in ("bin/%s.py", "dotfiles/%s.plist"):
        check(not (ROOT / (gone % "session-auto-resume")).exists(), (gone % "session-auto-resume") + " is back.")


def check_monitoring_only_class_holds() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "monitoring_only.test.py")])
    check(result.returncode == 0, "Monitoring-only class regression: " + result.stdout + result.stderr)
    merge = (ROOT / "references/git-pr-deploy.md").read_text()
    for required in ("## Monitoring-only changes", "bin/monitoring_only.py", "never merges its own"):
        check(required in merge, "references/git-pr-deploy.md lost the monitoring-only merge policy: " + required)
    phrase = re.search(r'BAR_PHRASE = "([^"]+)"', (ROOT / "bin/monitoring_only.py").read_text())
    check(bool(phrase) and phrase.group(1) in (ROOT / "references/testing-strategy.md").read_text(),
          "references/testing-strategy.md no longer carries bin/monitoring_only.py BAR_PHRASE verbatim")
    check("§ Monitoring-only changes" in (ROOT / "rules/process.md").read_text(),
          "rules/process.md no longer points the merge exception at § Monitoring-only changes")


def check_config_branch_ownership() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "config_branches.test.py")])
    check(result.returncode == 0, "Config branch ownership regression: " + result.stdout + result.stderr)
    wired = effective_hooks()
    check("config_branches.py" in (ROOT / "hooks/config-status.sh").read_text(),
          "hooks/config-status.sh no longer names adoptable branches via bin/config_branches.py.")
    check("config_branches.py\" --root \"$REPO\" landable" in (ROOT / "hooks/config-status.sh").read_text(),
          "hooks/config-status.sh no longer lists landable branches to land at the next turn boundary.")
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "config_land_queue.test.py")])
    check(result.returncode == 0, "Config land marshal regression: " + result.stdout[-3000:] + result.stderr[-2000:])
    status = (ROOT / "hooks/config-status.sh").read_text()
    check("config_land_queue.py\" --root \"$REPO\" waiting --minutes 60" in status,
          "hooks/config-status.sh no longer warns at SessionStart about finished branches waiting over 1 h.")


def check_contract_suite_runs_criteria_in_parallel() -> None:
    probe = r"""
import importlib.util, json, sys, time
spec = importlib.util.spec_from_file_location("suite", sys.argv[1])
m = importlib.util.module_from_spec(spec); sys.modules["suite"] = m; spec.loader.exec_module(m)
def ok(): time.sleep(0.2); print("SKIP  b-bad: said by a check\nPASS  b-bad"); print("FAIL  a-ok", file=sys.stderr)
def bad(): m.check(False, "expected failure")
def boom(): raise ValueError("boom")
def slow(): raise m.LoadTimeout(["x"], 1, 2)
m.note_slow(["python3", "a/half.test.py"], 51, 100); m.note_slow(["python3", "a/quick.test.py"], 50, 100)
checks = {"a_ok": ok, "b_bad": bad, "c_boom": boom, "d_slow": slow}
ids = ["a-ok", "b-bad", "c-boom", "d-slow"]
def verdicts(jobs):
    return sorted((c, bool(msgs), load) for c, msgs, load, _ in m.run_criteria(ids, checks, jobs, {"d-slow": 9}))
def killed(): m.os.kill(m.os.getpid(), 9)
def leaves(): __import__("threading").Thread(target=time.sleep, args=(60,)).start()
def hangs(): time.sleep(60)
both = [verdicts(1), verdicts(2)]
checks.update(e_killed=killed, f_hangs=hangs, g_leaves=leaves, **{m.SERIAL_CRITERIA[0].replace("-", "_"): hangs})
ids += ["e-killed", "f-hangs", "g-leaves", m.SERIAL_CRITERIA[0]]
m.os.environ["AGENT_CONFIG_SUITE_CRITERION_S"] = "2"; m.end_process.__defaults__ = (1,)
print(json.dumps([*both, sorted((c, msgs, load) for c, msgs, load, _ in m.run_criteria(ids, checks, 2, {}))]))
"""
    result = run([sys.executable, "-c", probe, str(ROOT / "hooks/config-contract.test.py")])
    try:
        one, two, lost = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        check(False, "the parallel runner probe printed no verdicts:\n" + result.stdout[-800:] + result.stderr[-800:])
        return
    check([l for l in result.stdout.splitlines() if l.startswith("SLOW")] == ["SLOW  half.test.py: 51 s of 100 s; run its cases in parts"],
          "a test file past half its limit is not named, or a quick one is: " + result.stdout[-400:])
    want = [["a-ok", False, False], ["b-bad", True, False], ["c-boom", True, False], ["d-slow", True, True]]
    check(one == want, f"one worker gave the wrong verdicts: {one}")
    check(two == one, f"two workers disagree with one: {two} vs {one}")
    ends = {"e-killed": "check for e-killed ended without an answer, exit -9",
            **{cid: f"check for {cid} did not end within 2 s and was stopped" for cid in ("f-hangs", SERIAL_CRITERIA[0])}}
    check({c: said[0] for c, said, _ in lost if c in ends} == ends, f"a worker that was killed or hangs is not named: {lost}")
    check([[c, bool(said), load] for c, said, load in lost if c not in ends] == [*want, ["g-leaves", False, False]],
          f"it took other criteria with it, or an answer whose process stayed does not count: {lost}")
    check([l.partition(":")[0] for l in result.stdout.splitlines() if l.startswith("LEFT")] == ["LEFT  g-leaves"],
          "a process that stays after its answer is not named, or another one is: " + result.stdout[-400:])
    verdicts = [line for line in (result.stdout + result.stderr).splitlines() if line.startswith(("PASS  ", "FAIL  ", "SKIP  "))]
    check(not verdicts and result.stdout.count("  SKIP  b-bad: said by a check") == 3, f"a check's own words count as a verdict: {verdicts}")
    for cid in SERIAL_CRITERIA:
        check(cid in CRITERION_IDS, f"SERIAL_CRITERIA names {cid}, which is no criterion")
    check("AGENT_CONFIG_SUITE_JOBS" in (ROOT / "hooks/config-contract.test.py").read_text(),
          "the worker count must stay overridable with AGENT_CONFIG_SUITE_JOBS")


def check_config_landing_serializes_concurrent_landers() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "config-land-check.test.py")],
                 timeout=max(180, RUN_TIMEOUT_S))
    check(result.returncode == 0, "Config landing lock regression: " + result.stdout + result.stderr)


def check_pr_landing_gate_refuses_missing_rows() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "pr-landing-gate.test.py")])
    check(result.returncode == 0, "PR landing gate regression: " + result.stdout + result.stderr)
    check('landing_check "$branch"' in (ROOT / "hooks" / "intent-ledger.sh").read_text(),
          "intent-ledger.sh gate PASS no longer runs the landing-gate checker")

def check_guarded_rollback_keeps_native_proof() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/guarded_rollback.test.py")])
    check(result.returncode == 0, "guarded rollback fixtures failed:\n" + result.stdout[-1500:] + result.stderr[-1500:])
    deploy = read("references/git-pr-deploy.md")
    check("### Guarded rollback authority" in deploy and "bin/guarded_rollback.py" in deploy,
          "Guarded rollback lost its owning protocol")
    ledger = read("bin/decision_ledger.py")
    check("guarded_rollback.capture_merges(payload)" in ledger,
          "Native merge/deploy execution receipts are no longer captured")

def check_kpi_default_builds_and_asks_only_the_human_step() -> None:
    """The KPI default: build every part, ask Simon only the human-only step (the remote read-route case)."""
    result = run(["/usr/bin/python3", str(ROOT / "bin/connector_registry.test.py")])
    check(result.returncode == 0, "Connector registry, server read-role included, failed: " + result.stdout + result.stderr)
    check(read("bin/connector_registry.test.py").count("server_role") >= 3, "the server read-role cases are gone")
    # Replay on the live work registry when this host has it: the Simon steps are the mint alone.
    import importlib.util
    spec = importlib.util.spec_from_file_location("registry_for_kpi_default", ROOT / "bin/connector_registry.py")
    registry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(registry)
    try:
        roots = registry.load_all(registry.read_identity())
    except Exception:
        roots = []
    for root in roots:
        for route in registry.flat_routes(root):
            if route["provider"] != "supabase" or route["route"] != "supabase-readonly-server":
                continue
            steps = (route.get("auth") or {}).get("steps") or []
            human = [s for s in steps if s.startswith("Simon:")]
            check(steps and all(s.startswith(("Simon:", "Agent:")) for s in steps),
                  "supabase-readonly-server steps must each name Simon or Agent")
            check(len(human) == 3 and "sql/new" in human[0] and "vault.create_secret" in human[1]
                  and "minted" in human[2], "supabase-readonly-server asks Simon more than the role mint")
            check(route.get("readOnly") is True, "supabase-readonly-server lost read-only")


def check_broker_task_runner_keeps_boundary() -> None:
    result = subprocess.run(["/usr/bin/python3", str(ROOT / "bin/data_broker.test.py")], capture_output=True, text=True, timeout=60)
    check(result.returncode == 0, "Task broker regression tests failed: " + result.stdout + result.stderr)
    result = subprocess.run(["/usr/bin/python3", str(ROOT / "bin/rollout_sources.test.py")], capture_output=True, text=True, timeout=60)
    check(result.returncode == 0, "Rollout source coverage fixtures failed: " + result.stdout + result.stderr)
    text = " ".join(read("references/connectors-setup.md").split())
    for phrase in ("bounded event-driven runner", "10 hours or 100 reads", "BROKER DONE:",
                   "unique `request-id`", "15-second statement timeout", "one server-scoped read-only role",
                   "Simon explicitly authorizing", "never a read request in its chat",
                   "DON'T put any other production key on a server"):
        check(phrase in text, "Remote data runner policy lost: " + phrase)


def check_guarded_rollout_controls_before_rollback() -> None:
    """An automatic rollback is a production write: only a hard signal allows it, and no agent grants a merge."""
    text = " ".join(read("references/git-pr-deploy.md").split("### Guarded rollout", 1)[-1].split("### Prod check", 1)[0].split())
    for required in ("agent-created authorization flag alone cannot grant a merge", "every observation stays read-only",
                     "SOFT signals never authorize an automatic rollback"):
        check(required in text, "Guarded rollout lost: " + required)


def check_merge_word_runs_deploy_tldr() -> None:
    deploy = " ".join((ROOT / "references/git-pr-deploy.md").read_text().split())
    for required in ("### A merge word runs the Deploy TLDR", "run every step of that PR's Deploy TLDR in its order",
                     "feature-switch or flag turn-ons", "only when its `Check:` or `Smoke:` fails",
                     "only when Simon said to keep it off", "the PR text is ours, not his",
                     "outside the merged PR's Deploy TLDR", "never as a new ask"):
        check(required in deploy, "references/git-pr-deploy.md lost the merge-word scope: " + required)
    section = "§ A merge word runs the Deploy TLDR"
    for path in ("rules/process.md", "rules/connectors.md", "skills/sk/skills/ship-pr/SKILL.md",
                 "references/planning-and-tracking.md", "bin/pr-landing-gate.py"):
        check(section in " ".join((ROOT / path).read_text().split()), f"{path} does not point at {section}")
    process = " ".join((ROOT / "rules/process.md").read_text().split())
    check("switch turn-ons included" in process and "unless he says keep it off" in process,
          "rules/process.md lost the always-on merge-word line")
    ship = " ".join((ROOT / "skills/sk/skills/ship-pr/SKILL.md").read_text().split())
    check("normal numbered step that runs on Simon's merge word" in ship and "trigger condition" in ship,
          "ship-pr no longer writes activation as a normal Deploy TLDR step")
    gate_src = (ROOT / "bin" / "pr-landing-gate.py").read_text()
    check("SECOND_APPROVAL" in gate_src and "not part of" in gate_src,
          "The landing gate no longer fails a Deploy TLDR step held for a second approval")


def check_lean_long_running_sessions() -> None:
    gateway = run([sys.executable, str(ROOT / 'bin/herdr.test.py')])
    check(gateway.returncode == 0, "bin/herdr.test.py failed: " + (gateway.stdout + gateway.stderr)[-1000:])
    out = run([sys.executable, str(ROOT / 'bin/session_rotate.test.py')])
    check(out.returncode == 0, "bin/session_rotate.test.py failed: " + (out.stdout + out.stderr)[-600:])
    alloc = (ROOT / "bin" / "machine_allocator.py").read_text()
    check("session_rotate.start_due()" in alloc, "machine_allocator.py fill no longer starts due rotations")
    launch = (ROOT / "bin" / "claude-launch.py").read_text()
    check("lower_worker_priority()" in launch and "'.local' / 'bin' / 'claude'" in launch,
          "claude-launch.py lost the worker priority or the newest-build selection")
    check("lower_worker_priority(env)" in (ROOT / "bin" / "agent_runtime.py").read_text(),
          "the Codex launcher no longer lowers a delegated worker's priority")


def check_herdr_gateway_matches_the_real_hc() -> None:
    live = run([sys.executable, str(ROOT / "bin/herdr_live.test.py")])
    check(live.returncode == 0, "bin/herdr_live.test.py failed: " + (live.stdout + live.stderr)[-1000:])


def check_destructive_changes_prove_readers_and_failing_tests() -> None:
    method = " ".join((ROOT / "references/testing-strategy.md").read_text().split())
    for required in ("## Prove each test fails without the change", "on every Standard and Deep PR",
                     "`base fails`", "`mutant <break>: FAILED`", "one mutant per guarded rule",
                     "a mutant the test passes is a GAP row", "`n/a: <why>`", "`Fails without the change` column",
                     "fails without the change (§ Prove each test fails without the change)"):
        check(required in method, "Fails-without-the-change method lost: " + required)
    deploy = " ".join((ROOT / "references/git-pr-deploy.md").read_text().split())
    for required in ("deletes, purges or expires stored rows, or adds or moves a scheduled job, migration or not",
                     "`Reader | Lookback it needs | Source`", "2x the longest reader's lookback",
                     "0 must-stay rows deleted", "every row still in flight", "time the capped run at production volume",
                     "set a lock timeout and a statement timeout", "no client role can call it",
                     "pick a slot no other job uses", "a rollback the tests apply twice", "after the first scheduled run"):
        check(required in deploy, "Destructive-change checks lost: " + required)
    for path in ("skills/sk/skills/ship-review/SKILL.md", "skills/sk/skills/ship-full-detailed-workflow/SKILL.md"):
        text = " ".join((ROOT / path).read_text().split())
        check("§ Prove each test fails without the change" in text,
              f"{path} does not point at testing-strategy.md § Prove each test fails without the change")
    gate_src = (ROOT / "bin" / "pr-landing-gate.py").read_text()
    check("def check_fails_without" in gate_src and "FAILS_COLUMN" in gate_src and "SURVIVED" in gate_src,
          "The landing gate no longer checks the Fails without the change column")


def check_value_safety_answers_four_questions() -> None:
    method = " ".join((ROOT / "references/testing-strategy.md").read_text().split())
    for required in ("## Value safety: five answers before a money or access change is handed back",
                     "`Happy path:`", "`Failure re-enacted:`", "`Wrong recipient:`", "`Incident replay:`",
                     "`Provider lifecycle:`", "`Residual risk:`", "under `### Provider lifecycle`",
                     "List the cases from the provider's own docs", "11 rows minimum",
                     "zero `GAP`", "Give the § Independent judges panel", "zero added blocking requests", "on every platform it occurred on",
                     "receives nothing", "DO replay every proven production incident case",
                     "production's live definitions", "scratch database", "a fixture-only replay is UNKNOWN"):
        check(required in method, "Value safety method lost: " + required)
    for path in ("skills/sk/skills/ship-full-detailed-workflow/SKILL.md",
                 "skills/sk/skills/ship-verify-with-prod-data/SKILL.md"):
        text = " ".join((ROOT / path).read_text().split())
        check("Value safety" in text, f"{path} does not invoke testing-strategy.md § Value safety")
    gate_src = (ROOT / "bin" / "pr-landing-gate.py").read_text()
    check('"Value safety": "Value safety"' in gate_src and "check_value_safety" in gate_src,
          "The landing gate no longer owns a Value safety row")
    check("def check_lifecycle_matrix" in gate_src and "PROVIDER_CASES = 11" in gate_src,
          "The landing gate no longer checks the Provider lifecycle matrix")


def check_design_diff_measures_changed_regions() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin" / "design-diff.test.py")])
    check(result.returncode == 0, "Design diff regression: " + result.stdout + result.stderr)


def check_design_type_match_names_weight_from_strokes() -> None:
    # Pillow ships with Homebrew python3 (Brewfile); /usr/bin/python3 does not carry it.
    brew = Path("/opt/homebrew/bin/python3")
    result = subprocess.run([str(brew) if brew.is_file() else "python3",
                             str(ROOT / "bin" / "design-type-match.test.py")],
                            capture_output=True, text=True, timeout=300)
    check(result.returncode == 0, "Design type match regression: " + result.stdout + result.stderr)


def python_playwright_spec() -> str:
    """The Python Playwright wheel whose browser this machine has."""
    # Pin the Python binding to the global Node Playwright's minor release, whose Chromium README setup installs:
    # an unpinned offline resolve takes the newest cached wheel, whose browser may be missing (the fix for 1.66.0
    # entering the uv cache beside installed 1.65 browsers). Same pairing as dotfiles/remote-box-userspace.sh.
    # Node Playwright comes from bin/node_playwright.py's shared lookup (global npm root, then each nvm Node),
    # because the suite's PATH can reach an older npm than nvm's default (the fix for an unpinned 1.66.0 wheel
    # whose browser was missing while Node Playwright 1.65 lived under nvm).
    spec = 'playwright'
    sys.path.insert(0, str(ROOT / 'bin'))
    import node_playwright
    for found in node_playwright.find(ROOT)[0]:
        node_pkg = Path(found, 'package.json')
        version = json.loads(node_pkg.read_text()).get('version', '') if Path(found).name == 'playwright' else ''
        if version.count('.') >= 1:
            major, minor = version.split('.')[:2]
            spec = f'playwright~={major}.{minor}.0'
            break
    return spec


def check_dashboard_runtime_preserves_completion() -> None:
    check(not (ROOT / "bin/workflow-dashboard.html").exists(), "The plan's page is back (Simon, 25 Dec 2026: remove all of the gooey)")
    result = run([sys.executable, str(ROOT / "bin/workflow-dashboard.test.py")])
    check(result.returncode == 0, "Plan record regression: " + result.stdout + result.stderr)


def check_mockup_shell_preserves_reviewed_deep_links() -> None:
    shell = ROOT / "bin" / "mockup-shell.html"
    check(shell.is_file(), "Missing mockup shell runtime")
    source = shell.read_text()
    required = ("readShellRoute", "stateExists", "applyShellRoute", "new URLSearchParams(location.hash.replace",
                "currentFlashSelector", "currentState && currentState.flashSelector", "def.flashSelector",
                "presentation-highlight", "dashboard-mockup-route")
    check(all(token in source for token in required), "Mockup route/highlight contract is incomplete")
    check(all(token not in source for token in ("function deepDiff", "function renderDiff", 'id="history-diff"')),
          "Design history exposes implementation field-diff controls")
    shared = (ROOT / "bin" / "presentation-shell.html").read_text()
    check("connect-src 'none'" in shared and "setCollapsed" in shared and "setTheme" in shared,
          "Shared frame lost offline policy, sidebar or theme behavior")
    check(all(token not in shared for token in ('id="copy-spec"', 'id="save-html"', '<textarea')),
          "Shared design viewer exposes implementation or export controls")
    decision = (ROOT / "bin" / "decision-artifact.html").read_text()
    check(all(token in decision for token in ("feedback=SPEC.feedback===true", 'id="generate-copy"', "navigator.clipboard.writeText(text)", "snapshot===revision")),
          "Proposal response must be explicit, fresh and copied in one action")
    check(all(token not in decision for token in ("position:fixed", "generate-response", "copy-response", "data-count", "data-select-all")),
          "Proposal cards restored covering chrome or separate response actions")
    for adapter in ("mockup-build.py", "design-board.py", "decision-artifact.py"):
        check("compose(" in (ROOT / "bin" / adapter).read_text(), f"{adapter} bypasses the shared frame")


# The coverage ratchet: a criterion with no check, or a check with no criterion, is a bug.
# --------------------------------------------------------------------------------------

def check_process_inspection_keeps_arguments_private() -> None:
    rule = (ROOT / "rules/process.md").read_text()
    check("Private process inspection" in rule and "keep arguments and environment values private" in rule,
          "The always-on rule must route private inspection")
    policy = (ROOT / "references/dev-server-hygiene.md").read_text()
    check(all(part in policy for part in (
        "names and metadata only", "arguments and environment values out",
        "capture them inside a local", "never weaken that check to a name match",
        "launch receipt, start time, parent/group and cwd", "existing orphan-cleanup gate",
    )), "Process privacy must preserve exact ownership and orphan-cleanup gates")
    # Reject the original leaking recipe and reversed/long-form flag variants in guidance.
    unsafe_pgrep = re.compile(r"\bpgrep\s+(?:-[a-z]*f[a-z]*[la]|-[a-z]*[la][a-z]*f|[^`\n]*--list-full)")
    docs = [*(ROOT / "rules").glob("*.md"), *(ROOT / "references").glob("*.md"),
            *(ROOT / "skills/sk/skills").glob("*/SKILL.md")]
    for path in docs:
        guidance = "\n".join(line for line in path.read_text().splitlines()
                             if not line.lstrip().startswith("**DON'T print full command lines"))
        check(not unsafe_pgrep.search(guidance),
              f"Full-argument process listing in {path.relative_to(ROOT)}")
    cleanup = (ROOT / "skills/sk/skills/meta-cleanup-worktrees/SKILL.md").read_text()
    check("no process is cwd'd in the worktree" in cleanup and "it never covers a process" in " ".join(cleanup.split())
          and "workflow-dashboard.py\" stop" not in cleanup,
          "Cleanup must block on every process in the folder: the viewer that had an exception is gone")
    # Exercise the documented command against our own harmless child, never another session.
    import shlex
    sentinel = "PROCESS_PRIVACY_TEST_SENTINEL"
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", sentinel],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        recipe = re.search(r"`(ps -p <pid> -o [^`]+)`", policy)
        check(recipe is not None, "Document a known-PID inspection command")
        if recipe:
            result = run(shlex.split(recipe.group(1).replace("<pid>", str(child.pid))))
            check(result.returncode == 0 and str(child.pid) in result.stdout
                  and sentinel not in result.stdout + result.stderr,
                  "Known-PID inspection must identify the child without revealing its arguments")
        control = run(["ps", "-p", str(child.pid), "-o", "args="])
        check(sentinel in control.stdout, "The private fixture must carry the argument being excluded")
    finally:
        child.terminate()
        child.wait(timeout=5)

    # No real process enumeration or signals: exercise every reporting path on fake candidates.
    with tempfile.TemporaryDirectory() as temp:
        fixture = Path(temp)
        mockbin = fixture / "mockbin"
        mockbin.mkdir()
        cwd = fixture / "workspace"
        (cwd / ".git").mkdir(parents=True)
        (cwd / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        rows = fixture / "rows"
        fixture_rows = "\n".join((
            f"71001 1 25.0 10:00 node next-worker {sentinel}",
            f"71002 1 0.0 10:00 node next-worker {sentinel}",
            f"71003 999 25.0 10:00 node next-worker {sentinel}",
            f"71004 1 0.0 10:00 node chrome-devtools-mcp {sentinel}",
            f"71005 1 25.0 00:01 node next-worker {sentinel}",
            f"71007 1 0.0 20:00 /Applications/Agent Host/codex exec --output-last-message report.md {sentinel}",
            f"71008 1 90.0 20:00 /opt/codex exec next-worker {sentinel}",
            f"71009 1 0.0 20:00 node wrangler dev {sentinel}",
            f"71010 1 90.0 20:00 codex exec next-worker {sentinel}",
            f"71011 1 90.0 20:00 /Applications/Agent Host/claude -p next-worker {sentinel}",
        )) + "\n"
        rows.write_text(fixture_rows)
        scripts = {
            "ps": '#!/bin/bash\nif [ -f "$TEST_TERMINATED" ]; then '
                  'awk \'$1 != 71001\' "$TEST_PS_ROWS"; else /bin/cat "$TEST_PS_ROWS"; fi\n',
            "lsof": '#!/bin/bash\nprintf "n%s\\n" "$TEST_CWD"\n',
            "pgrep": '#!/bin/bash\ncase "$2" in 71001) echo 71006;; 71007) echo 71012;; esac\n',
        }
        for name, source in scripts.items():
            executable = mockbin / name
            executable.write_text(source)
            executable.chmod(0o755)
        init = fixture / "bash-init"
        init.write_text('kill() { if [ "$1" = -0 ]; then '
                        'case "$2" in 71001|71006) [ ! -f "$TEST_TERMINATED" ]; return;; *) return 0;; esac; fi; '
                        'printf "%s\\n" "$*" >> "$TEST_SIGNAL_LOG"; : > "$TEST_TERMINATED"; }\n'
                        'sleep() { :; }\n')
        state = fixture / "terminated"
        signals = fixture / "signals"
        env = {**fixture_env(), "PATH": str(mockbin) + os.pathsep + os.environ.get("PATH", ""),
               "BASH_ENV": str(init), "TEST_PS_ROWS": str(rows), "TEST_CWD": str(cwd),
               "TEST_TERMINATED": str(state), "TEST_SIGNAL_LOG": str(signals), "HOME": str(fixture)}
        killer = ROOT / "bin/kill-orphan-workers.sh"
        for flag in ("--list", "--dry-run", ""):
            state.unlink(missing_ok=True)
            result = run(["bash", str(killer), *([flag] if flag else [])], env=env)
            check(result.returncode == 0 and sentinel not in result.stdout + result.stderr,
                  f"Orphan {flag or 'termination'} output must hide argument values")
            check(all(pid in result.stdout for pid in ("71001", "71004", "71007", "71008", "71009", "71010", "71011"))
                  and all(pid not in result.stdout for pid in ("71002", "71003", "71005")),
                  "Candidate privacy must preserve parent, age and framework CPU gates")
            if flag != "--list":
                check(all(f"Retained pid {pid}" in result.stdout for pid in ("71004", "71007", "71008", "71009", "71010", "71011")),
                      "Old agent candidates must be explicitly retained, including adopted and hot Codex workers")
        check(set(signals.read_text().splitlines()) == {"-TERM 71001", "-TERM 71006"},
              "Initial signals and rescan must preserve agent roots and their children while clearing eligible framework families")
        state.unlink(missing_ok=True)
        home_bin = fixture / ".agents/bin"
        home_bin.mkdir(parents=True)
        (home_bin / "kill-orphan-workers.sh").symlink_to(killer)
        previous_signals = signals.read_text()
        sweep = ROOT / "hooks/orphan-worker-sweep.sh"
        check(run(["bash", str(sweep)], env=env).stdout.strip() == "",
              "The synchronous start hook ran the slow detector instead of printing the cached report")
        run(["bash", str(sweep), "--refresh"], env=env)  # the async SessionStart hook writes the cache
        result = run(["bash", str(sweep)], env=env)
        check(result.returncode == 0 and sentinel not in result.stdout + result.stderr
              and "71001" in result.stdout and "eligible framework candidate" in result.stdout
              and "retained; owner not proven ended" in result.stdout
              and "CLEAR THESE NOW" not in result.stdout and signals.read_text() == previous_signals,
              "Session-start report must distinguish retained agents, hide arguments and remain read-only")
        worker = run(["bash", str(sweep)], env={**env, "AGENT_DELEGATED_WORKER": "1"})
        check(worker.returncode == 0 and worker.stdout.strip() == "",
              "A delegated worker received the orphan report its supervisor owns")
        rows.write_text("\n".join(line for line in fixture_rows.splitlines()
                                  if line.split()[0] in {"71004", "71007", "71008", "71009", "71010", "71011"}) + "\n")
        result = run(["bash", str(killer)], env=env)
        check(result.returncode == 0 and signals.read_text() == previous_signals
              and "No eligible framework families" in result.stdout and sentinel not in result.stdout + result.stderr,
              "Agent-only inventory must exit without any signal or escalation")


def check_suite_timeout_scales_with_host_load() -> None:
    for load1, cpus, want in ((0.5, 8, 120), (8.0, 8, 120), (16.0, 8, 240), (63.0, 8, 600),
                              (3.0, 1, 360), (2.0, None, 240), (2.0, 0, 240)):
        got = load_scaled_timeout(load1, cpus)
        check(got == want, f"load_scaled_timeout({load1}, {cpus}) returned {got}, expected {want}")
    global RUN_TIMEOUT_S
    saved = RUN_TIMEOUT_S
    try:
        RUN_TIMEOUT_S = 0.2
        try:
            run(["sleep", "1"])
            check(False, "run() ignored RUN_TIMEOUT_S: a child past the default timeout did not raise TimeoutExpired")
        except subprocess.TimeoutExpired:
            pass
        result = run(["sleep", "0.5"], timeout=10)
        check(result.returncode == 0, "run() overrode an explicit per-call timeout with the default")
        probe = "import os; print(os.environ.get('AGENT_TEST_TIME_SCALE', ''), os.environ.get('KEEP', ''))"
        seen = run([sys.executable, "-c", probe], timeout=30, env=dict(os.environ, KEEP="kept")).stdout.split()
        check(len(seen) == 2 and float(seen[0]) >= 1.0 and seen[1] == "kept",
              f"run() must pass AGENT_TEST_TIME_SCALE (>= 1) to each child, keeping a caller's env, got {seen}")
        RUN_TIMEOUT_S = 0.2
        try:
            run(["sleep", "1"])
        except LoadTimeout as e:
            check(e.first == 0.2 and e.timeout == 0.4 and "timed out under load" in str(e),
                  f"a second timeout must say it timed out under load after a doubled retry, got {e}")
        except subprocess.TimeoutExpired:
            check(False, "a child timing out twice must raise LoadTimeout, not a bare TimeoutExpired")
        with tempfile.TemporaryDirectory() as tmp:
            mark = Path(tmp) / "first"
            slow_once = f"if [ -e {mark} ]; then exit 0; fi; touch {mark}; sleep 2"
            RUN_TIMEOUT_S = 0.5
            result = run(["bash", "-c", slow_once])
            check(result.returncode == 0, "a child slow only on its first try must pass on the retry")
    finally:
        RUN_TIMEOUT_S = saved


def check_config_changes_corroborate_local_records_and_practice() -> None:
    result = run(["/usr/bin/python3", str(ROOT / "bin/config_evidence.test.py")])
    check(result.returncode == 0, f"bin/config_evidence.test.py failed:\n{result.stdout[-1500:]}")


def check_asks_close_only_after_observed_outcomes():
    result=run(["/usr/bin/python3",str(ROOT/"bin/outcome_verification.test.py")])
    check(result.returncode==0,"Outcome proof/Stop/KPI regression failed:\n"+result.stdout+result.stderr)
    for path, words in (("KPIS.md",("observedBeforeCloseRatio","asksReopenedAfterClose")),
                        ("bin/config-land-check.py",("outcome_verification.config_landed",)),
                        ("bin/nightly_learning.py",("outcome_verification.scan()","outcome-lessons.md")),
                        ("bin/kpi.py",("outcome_verification.metrics",)),
                        ("references/planning-and-tracking.md",("next 10 real Linux","consecutive clean"))):
        for word in words:check(word in read(path),path+" lost outcome wiring: "+word)


def check_kpis_file_holds_five_kpis_and_steers_every_change() -> None:
    result = run(["python3", str(ROOT / "bin/kpi.test.py")])
    check(result.returncode == 0, f"bin/kpi.test.py failed:\n{result.stdout[-1500:]}")


def check_answers_are_verified_before_they_reach_simon():
    result = run([sys.executable, str(ROOT / 'bin/answer_verification.test.py')])
    check(result.returncode == 0, 'answer verification regression: ' + result.stdout[-1500:] + result.stderr[-500:])
    check('answer_verification.verdict(said, payload)' not in read('bin/obligations.py'),
          'verification advice must not reopen an answered turn')
    check('quality.correctedAnswerRate' in read('KPIS.md') and '"quality.correctedAnswerRate"' in read('bin/kpi.py'),
          'the accuracy SLI is no longer measured against its KPIS.md target')


def check_stop_blocks_are_scored_and_repaired():
    result = run([sys.executable, str(ROOT / 'bin/stop_blocks.test.py')])
    check(result.returncode == 0, 'stop block scoring regression: ' + result.stdout[-1500:] + result.stderr[-500:])
    check('bin/stop_blocks.py hook' in read('contracts/prompt_hooks.json'), 'nothing scores the Stop blocks in the background')


def check_replies_put_simons_part_first():
    result = run([sys.executable, str(ROOT / 'bin/reply_shape.test.py')])
    check(result.returncode == 0, 'reply shape regression: ' + result.stdout[-1500:] + result.stderr[-500:])
    check('reply_shape.verdict(said, payload)' not in read('bin/obligations.py'), 'reply shape must not reopen Stop')
    check('from reply_shape import context_for' in read('bin/prompt_hook.py'), 'the prompt hook lost the reply-shape line')
    check('"$A/output-styles" "$C/output-styles"' in read('bin/agents-link.sh'), 'agents-link.sh no longer links the output style')


def check_data_verdicts_are_corroborated_and_scored():
    result = run([sys.executable, str(ROOT / 'bin/kpi_verdict.test.py')])
    check(result.returncode == 0, 'kpi_verdict regression: ' + result.stdout[-1500:] + result.stderr[-500:])


def check_config_deps_stay_current():
    result = run([sys.executable, str(ROOT / 'bin/deps_update.test.py')])
    check(result.returncode == 0, 'deps_update regression: ' + result.stdout[-1500:] + result.stderr[-500:])
    check('AGENT_DEPS_UPDATE"] = "off"' in read('bin/nightly_learning.test.py'), 'the nightly test can upgrade the host')
    check('deps_update.nightly()' in read('bin/nightly_learning.py'), 'the nightly run no longer updates dependencies')
    result = run([sys.executable, str(ROOT / 'bin/machine_needs.test.py')])
    check(result.returncode == 0, 'machine_needs regression: ' + result.stdout[-500:] + result.stderr[-1500:])
    check('machine_needs.nightly()' in read('bin/nightly_learning.py'), 'the nightly run no longer completes the other machines')
    check('# deps: github BurntSushi/ripgrep' in read('dotfiles/remote-box-userspace.sh'), 'the ripgrep pin lost its deps marker')


def check_observable_builds_and_maintained_mainstream_evidence():
    result = run([sys.executable,str(ROOT/'bin/machine_allocator.test.py'),'FleetEventHooks'])
    check(result.returncode==0,'background observation isolation regression: '+result.stdout+result.stderr)
    for path, words in (
        ('rules/engineering-standards.md',('KPIS.md','real use')),
        ('references/contracts-and-outcomes.md',('criterion','cadence','deadline','Batch','merge-queue')),
        ('skills/sk/skills/work-full-detailed-workflow/SKILL.md',('Evidence from plan through real use','Missing evidence')),
        ('bin/pr-landing-gate.py',('product_gate',)),
        ('bin/kpi.py',('observability',))):
        for word in words:
            check(word in read(path),path+' lost '+word)


def check_agent_roles_have_one_source_and_mark_only_role_spaces() -> None:
    import re
    roles = json.loads(read("contracts/agent_roles.json"))["roles"]
    from_json = {(r["role"], r["space"]) for r in roles if r.get("space")}   # the worker row has no space
    section = read("references/parallelization.md").split("### Agent roles", 1)[1].split("\n### ", 1)[0]
    from_table = {(m.group(1).lower(), m.group(2)) for m in re.finditer(r"^\| (\w+) \| `([^`]+)` \|", section, re.M)}
    check(from_json == from_table, f"agent_roles.json {sorted(from_json)} differs from the Agent roles table {sorted(from_table)}")
    settings = json.loads(read("dotfiles/herdr-app/settings.json"))
    check(settings.get("agent_roles") == "~/.agents/contracts/agent_roles.json",
          "dotfiles/herdr-app/settings.json must point agent_roles at ~/.agents/contracts/agent_roles.json")


def check_a_test_stays_out_of_live_state() -> None:
    seen = []
    watched(lambda cmd, **kw: seen.append(kw["env"]["LIVE_ROOTS"].split(os.pathsep)))(["x.test.py"])
    kept = str(ROOT / "state/worker-liveness/lost-reports/t1.json")
    check(any(kept.startswith(root) for root in seen[0]), "a text a test keeps in this checkout, which its hand-over sends on, is not watched")
    with tempfile.TemporaryDirectory() as tmp:
        live, own, note = Path(tmp, "live"), Path(tmp, "own"), Path(tmp, "note")
        live.mkdir(), own.mkdir()
        (live / "old").write_text("x")
        child = f"import sqlite3; sqlite3.connect({str(live / 'rows.db')!r}).close()"
        body = (f"import os, subprocess, sys\nopen({str(own / 'a')!r}, 'w').close()\nopen({str(live / 'old')!r}).read()\nopen({str(live / 'x.lock')!r}, 'w').close()\n"
                f"os.makedirs({str(live)!r}, exist_ok=True)\n")
        for more, want in (("", []), (f"open({str(live / 'log')!r}, 'a').close()\nsubprocess.run([sys.executable, '-c', {child!r}])\n", ["log", "rows.db"])):
            (own / "t.py").write_text(body + more)
            env = {**os.environ, "LIVE_WRITES": str(note), "LIVE_ROOTS": f"{live}/", "PYTHONPATH": str(ROOT / "hooks/test-watch")}
            done = subprocess.run(["/usr/bin/python3", str(own / "t.py")], env=env, capture_output=True, text=True)
            got = sorted(Path(x.rpartition(" -> ")[2]).name for x in live_writes(str(note)))
            check(done.returncode == 0 and got == want, f"live writes named: {got}, wanted {want}: {done.stderr[-300:]}")


def check_suite_runs_at_background_priority() -> None:
    if os.environ.get("AGENT_CONFIG_SUITE_BG") == "0" or not os.access("/usr/sbin/taskpolicy", os.X_OK):
        return  # an explicit foreground run, or a host without macOS QoS
    pri = subprocess.run(["ps", "-o", "pri=", "-p", str(os.getpid())], capture_output=True, text=True).stdout.strip()
    check(os.environ.get("AGENT_CONFIG_SUITE_BG") == "1" and pri.isdigit() and 4 < int(pri) <= 20,
          f"The suite runs at scheduler priority {pri or '?'}, not the utility QoS clamp (taskpolicy -c utility): "
          "a config check would compete with a task's build.")
    child = subprocess.run(["/bin/sh", "-c", "ps -o pri= -p $$"], capture_output=True, text=True).stdout.strip()
    check(child.isdigit() and 4 < int(child) <= 20, f"A child of the suite runs at priority {child or '?'}: QoS is not inherited.")


def check_suite_reruns_only_named_or_last_failed_criteria() -> None:
    from unittest.mock import patch
    def unrelated():
        return 'no shared document references'
    def readme():
        return read('README.md')
    fixture = [('unrelated', 'unrelated'), ('readme', 'root readme')]
    with patch.dict(globals(), CRITERIA=fixture):
        chosen = affected_criteria(['README.md'], {'unrelated': unrelated, 'readme': readme})
        check([cid for cid, _ in chosen] == ['readme'],
              f'a root README change selected unrelated criteria through an empty token: {chosen}')
        check(is_full_selection(fixture, []), 'all selected criteria must qualify for exact-tree reuse')
        check(not is_full_selection(fixture[:1], []), 'a partial selection cannot record a full pass')
        with patch.dict(globals(), WITH_THEIR_PART={'unrelated'}):
            check(is_full_selection(fixture[1:], []), 'a criterion that runs with its part only is no gap in a full run')
        check(not is_full_selection(fixture, ['readme']), 'an explicit --only run remains filtered')
    real = set(CRITERION_IDS)
    def runs_setup_test():
        return 'run(["python3", str(ROOT / "bin" / "agent_setup.test.py")])'
    with patch.dict(globals(), CRITERIA=[('runs-setup', 'setup regression'), ('naming-no-pre-dotagents-names', 'naming')]):
        chosen = [cid for cid, _ in affected_criteria(['bin/boundaries.py'], {'runs_setup': runs_setup_test})]
        check(chosen == ['runs-setup', 'naming-no-pre-dotagents-names'],
              f'a module a run test copies into its fixture, and the repo-wide naming scan, must be selected: {chosen}')
    # ef354a64 (17 Dec 2026): obligations.py starts session-reaper.py, no test names it, and only the full run noticed.
    def runs_obligations_test():
        return 'run(["python3", str(ROOT / "bin" / "obligations.test.py")])'
    with patch.dict(globals(), CRITERIA=[('runs-obligations', 'asks resurface'), ('runs-setup', 'setup regression')]):
        started = [cid for cid, _ in affected_criteria(['bin/session-reaper.py'],
                                                       {'runs_obligations': runs_obligations_test, 'runs_setup': runs_setup_test})]
        own = {'runs_obligations': runs_obligations_test, 'runs_setup': runs_setup_test}
        with patch.dict(globals(), CRITERION_IDS=['runs-obligations', 'runs-setup']):
            check([own_criteria([f], own) for f in ('bin/obligations.py', 'bin/obligations.test.py', 'bin/session-reaper.py')]
                  == [['runs-obligations']] * 2 + [[]], "a small fix waits for its own test, and for no other program's")
        check(set(GUARDS) | WITH_THEIR_PART <= real, f"no criterion: {(set(GUARDS) | WITH_THEIR_PART) - real}")
        check(started == ['runs-obligations'], f'a program the tested module starts must select its criterion, and only that: {started}')
    # 28 Dec 2026: four changed lines in this file ran all 187 before a landing, on a server that then stood still.
    before = ('import os\nCRITERIA = [("a-one", "one"), ("b-two", "two")]\nLIMIT = 3\ndef helper(): return LIMIT\ndef check_a_one(): helper()\n'
              'def check_b_two(): pass\ndef select(): pass\ndef main(): select()\n')
    for what, new, want in (('nothing', before, set()), ('a comment', before.replace('def main', '# note\ndef main'), set()),
                            ('one check', before.replace('check_b_two(): pass', 'check_b_two(): assert 1'), {'b-two'}),
                            ('a helper of a helper', before.replace('LIMIT = 3', 'LIMIT = 4'), {'a-one'}),
                            ('a statement', before.replace('"two")', '"two more")'), {'b-two'}),
                            ('a new criterion', before.replace('("b-two"', '("c-new", "new"), ("b-two"') + 'def check_c_new(): pass\n', {'c-new'}),
                            ('a removed helper', before.replace('def helper(): return LIMIT\n', '').replace('helper()', 'pass').replace('LIMIT = 3\n', ''), {'a-one'}),
                            ('a removed helper that still has a caller', before.replace('def helper(): return LIMIT\n', '').replace('LIMIT = 3\n', ''), {'a-one'}),
                            ('the code that runs the suite', before.replace('def select(): pass', 'def select(): return 1'), None),
                            ('code no check uses', before + 'def loose(): pass\n', None), ('an import', before.replace('import os', 'import re'), None),
                            ('a broken file', 'def (', None)):
        got = changed_checks({}, before, new)
        check(got == want, f'{what} changed in the suite file must select {want}, not {got}')
    check(changed_checks({}, None, before) is None, 'an unreadable old suite file must select every criterion')
    with patch.dict(os.environ, AGENT_CONFIG_SUITE_BEFORE='no-such-commit-here'), patch.object(subprocess, 'run', wraps=subprocess.run) as asked:
        suite_before()
    check(asked.call_args_list[0].args[0][-1] == 'no-such-commit-here', 'a landing names the main this file is compared with')
    lists = before.replace('def check_a_one(): helper()', 'def check_a_one(): return CRITERIA')
    got = changed_checks({}, lists, lists.replace(', ("b-two", "two")', '').replace('def check_b_two(): pass\n', ''))
    check(got == {'a-one'}, f'a check that reads the whole list must run when a criterion leaves it: {got}')
    starts = before + 'def folder(): pass\nif __name__ == "__main__": folder(); main()\n'
    check(changed_checks({}, starts, starts.replace('def folder(): pass', 'def folder(): return 1')) is None,
          'code that prepares every run before main must select every criterion')
    with patch.dict(globals(), changed_checks=lambda checks, old: {'unrelated'}, suite_before=lambda: ''), patch.dict(globals(), CRITERIA=fixture):
        chosen = [cid for cid, _ in affected_criteria(['hooks/config-contract.test.py'], {'unrelated': unrelated, 'readme': readme})]
        check(chosen == ['unrelated'], f'a change to one check must select that check: {chosen}')
    with patch.dict(globals(), changed_checks=lambda checks, old: None, suite_before=lambda: ''), patch.dict(globals(), CRITERIA=fixture):
        chosen = affected_criteria(['hooks/config-contract.test.py'], {'unrelated': unrelated, 'readme': readme})
        check(chosen == fixture, f'a change to the running code must select every criterion: {chosen}')
    cheap = "structure-every-rule-is-indexed"
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "lastfailed.json"
        env = {**os.environ, "AGENT_CONTRACT_CACHE": str(cache), "AGENT_HOME": str(ROOT)}
        me = [sys.executable, str(Path(__file__).resolve())]
        only = run([*me, "--only", cheap], env=env)
        passed = [ln for ln in only.stdout.splitlines() if ln.startswith("PASS  ")]
        check(only.returncode == 0 and passed == [f"PASS  {cheap}"] and f"1 of {len(CRITERIA)} criteria" in only.stdout,
              f"--only must run just the matching criterion: rc={only.returncode} {only.stdout[-300:]!r}")
        check("recorded a clean full pass" not in only.stdout, "a filtered run must never record a full pass")
        cache.write_text(json.dumps({"failed": [cheap, "no-such-criterion"]}))
        again = run([*me, "--last-failed"], env=env)
        passed = [ln for ln in again.stdout.splitlines() if ln.startswith("PASS  ")]
        check(again.returncode == 0 and passed == [f"PASS  {cheap}"] and "1 recorded failure" in again.stdout,
              f"--last-failed must run just the recorded failures: {again.stdout[-300:]!r}")
        check(read_last_failed(cache) == ["no-such-criterion"],
              f"a passing rerun must clear its own ids and keep the others, got {read_last_failed(cache)}")
        cache.write_text(json.dumps({"failed": []}))
        empty = run([*me, "--last-failed", "--only", cheap], env=env)
        check(empty.returncode == 0 and "no recorded failures, running every criterion" in empty.stdout,
              f"--last-failed with nothing recorded must fall back to every criterion: {empty.stdout[-300:]!r}")
        none = run([*me, "--only", "zz-no-criterion-has-this"], env=env)
        check(none.returncode == 2, f"an --only matching nothing must exit 2, got {none.returncode}")
        chosen, _ = select_criteria([], True, Path(tmp) / "absent.json")
        check(len(chosen) == len(CRITERIA), "--last-failed with no cache file must select every criterion")
        sys.path.insert(0, str(ROOT / "bin"))
        import config_home
        def started(argv, platform="darwin", home=True, **env):
            """Whether main() came as far as running the criteria; none runs here."""
            with patch.dict(globals(), run_criteria=lambda *a: 1 / 0), patch.object(sys, "argv", ["suite", *argv]), patch.object(
                    sys, "platform", platform), patch.object(config_home, "is_home", return_value=(home, "")), patch.dict(
                    os.environ, {"AGENT_CONTRACT_CACHE": str(Path(tmp) / "none.json"), "AGENT_CONFIG_SUITE_HERE": "", **env}):
                try:
                    return main() != 2
                except ZeroDivisionError:
                    return True
        got = [started([]), started(["--last-failed"]), started(["--only", cheap]), started([], platform="linux"), started([], home=False),
               started([], AGENT_CONFIG_SUITE_HERE="1")]
        check(got == [False, False, True, True, True, True],
              f"by hand on the home Mac a whole run names GitHub's command, and nothing else is held back: {got}")


EXIT_LOAD_TIMEOUT = 75  # every failed criterion only timed out under load; bin/config-land-check.py retries
LAST_FAILED_NAME = "agent-config-contract-lastfailed.json"


def _git_in_root(*args: str) -> tuple[bool, str]:
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL)
    return r.returncode == 0, r.stdout.strip()


def last_failed_path() -> Path:
    """Per checkout and outside the tree: the worktree's own git dir, else the temp dir."""
    if os.environ.get("AGENT_CONTRACT_CACHE"):
        return Path(os.environ["AGENT_CONTRACT_CACHE"])
    ok, git_dir = _git_in_root("rev-parse", "--absolute-git-dir")
    if ok and git_dir:
        return Path(git_dir) / LAST_FAILED_NAME
    import hashlib
    return Path(MACHINE_TMP) / f"{hashlib.sha1(str(ROOT).encode()).hexdigest()[:12]}-{LAST_FAILED_NAME}"


def read_last_failed(path: Path) -> list[str]:
    try:
        got = json.loads(path.read_text(encoding="utf-8")).get("failed", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [x for x in got if isinstance(x, str)]


def write_last_failed(path: Path, failed: list[str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"failed": failed, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        print(f"note: could not write the last-failed cache {path}: {e}", file=sys.stderr)


DURATIONS_NAME = "agent-config-contract-durations.json"


def read_durations(path: Path) -> dict:
    """Seconds per criterion from the last runs, kept next to the last-failed cache, for longest-first order."""
    try:
        got = json.loads(path.with_name(DURATIONS_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in got.items() if isinstance(v, (int, float))} if isinstance(got, dict) else {}


def write_durations(path: Path, seen: dict) -> None:
    try:
        merged = dict(read_durations(path), **{k: round(v, 2) for k, v in seen.items()})
        target = path.with_name(DURATIONS_NAME)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(merged, sort_keys=True), encoding="utf-8")
        os.replace(tmp, target)
    except OSError as e:
        print(f"note: could not write the durations cache: {e}", file=sys.stderr)


def suite_jobs(count: int) -> int:
    """Worker processes for one run (pytest-xdist's -n): AGENT_CONFIG_SUITE_JOBS when set, else every CPU on
    Linux, where the suite host runs it, and 1 on macOS, where a run shares the Mac with Simon's own work.
    Each criterion runs alone in a forked worker, so its FAILURES, environment and cwd stay its own."""
    raw = os.environ.get("AGENT_CONFIG_SUITE_JOBS", "")
    if raw.isdigit() and int(raw) > 0:
        jobs = int(raw)
    else:
        jobs = (os.cpu_count() or 1) if sys.platform.startswith("linux") else 1
    return max(1, min(jobs, count))


@contextlib.contextmanager
def no_verdicts():
    """What a check prints itself is set in by two blanks where it reads like a verdict, so a run gives one for each criterion. On 31 Dec
    2026 a check ran main() and doubled two: whole results of GitHub were thrown away, and a server ran everything again."""
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            yield
    finally:
        for said, stream in ((out, sys.stdout), (err, sys.stderr)):
            stream.write(re.sub(r"^(?=(?:PASS|FAIL|SKIP|LOAD-TIMEOUT)  )", "  ", said.getvalue(), flags=re.M))
            stream.flush()


def run_criterion(cid: str, fn) -> tuple:
    """(cid, failure messages, timed out under load, seconds) for one criterion."""
    del FAILURES[:]
    load = False
    started = time.monotonic()
    try:
        with no_verdicts():
            fn()
    except LoadTimeout as e:
        FAILURES.append(f"check for {cid} {e}")
        load = True
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"check for {cid} raised {type(e).__name__}: {e}")
    return cid, list(FAILURES), load, time.monotonic() - started


# Criteria that time a process's CPU progress or a lock's wait: they run alone after the parallel pool, as
# pytest-xdist keeps a group on one worker (2026-12-12: the lock-lease check took a progressing holder over
# when 3 other workers held the 4-CPU host, and passed alone).
SERIAL_CRITERIA = ("config-landing-serializes-concurrent-landers",)
LINGER_S = 10  # what a criterion's process gets to end after its answer


def run_criteria(runnable: list, checks: dict, jobs: int, durations: dict):
    """Yield run_criterion results: in order with one job, else each from a process of its own, slowest recorded first
    (longest-processing-time scheduling) so the run ends near max(longest, total / jobs).

    No multiprocessing.Pool: it waits forever for a worker that was killed, and at its end it can hang on a lock a worker held when it got
    its SIGTERM (31 Dec 2026: a run stood for 7 hours after its last worker had ended). Here one thread starts every process and each has a
    pipe of its own, so one that ends without an answer is seen at once, and one over AGENT_CONFIG_SUITE_CRITERION_S is ended and named."""
    if jobs <= 1:
        for cid in runnable:
            yield run_criterion(cid, checks[cid.replace("-", "_")])
        return
    alone = [c for c in runnable if c in SERIAL_CRITERIA]
    order = sorted((c for c in runnable if c not in SERIAL_CRITERIA), key=lambda c: -durations.get(c, 1.0))
    sys.stdout.flush()  # a forked worker must not inherit, and repeat, lines still in the parent's buffer
    sys.stderr.flush()
    yield from in_processes(order, checks, jobs)
    yield from in_processes(alone, checks, 1)


def end_process(child, grace: float = LINGER_S) -> bool:
    """Whether a criterion's process ends by itself within `grace` seconds; else it is stopped. One that gave its answer still hangs on a
    thread it left."""
    child.join(grace)
    if child.exitcode is not None:
        return True
    child.kill()
    child.join()
    return False


def in_processes(waiting: list, checks: dict, jobs: int):
    import multiprocessing.connection
    fork, running = multiprocessing.get_context("fork"), {}
    limit = float(os.environ.get("AGENT_CONFIG_SUITE_CRITERION_S") or "inf")

    def answer(pipe, cid):
        pipe.send(run_criterion(cid, checks[cid.replace("-", "_")]))
    waiting = list(waiting)
    try:
        while waiting or running:
            while waiting and len(running) < jobs:
                cid, (reads, writes) = waiting.pop(0), fork.Pipe(duplex=False)
                child = fork.Process(target=answer, args=(writes, cid), daemon=True)
                child.start()
                writes.close()  # the child holds the only end that writes, so its death reads as the end of the pipe
                running[reads] = cid, child, time.monotonic()
            for reads in multiprocessing.connection.wait(list(running), timeout=1):
                cid, child, began = running.pop(reads)
                try:
                    got = reads.recv()
                except EOFError:
                    end_process(child)
                    got = cid, [f"check for {cid} ended without an answer, exit {child.exitcode}"], False, time.monotonic() - began
                reads.close()
                if not end_process(child):
                    print(f"LEFT  {cid}: it answered, and its process did not end within {LINGER_S} s: a thread it started still runs", flush=True)
                yield got
            for reads in [r for r, (_, _, began) in running.items() if time.monotonic() - began > limit]:
                cid, child, began = running.pop(reads)
                end_process(child, 0)
                reads.close()
                yield cid, [f"check for {cid} did not end within {limit:g} s and was stopped"], True, time.monotonic() - began
    finally:
        for _, child, _ in running.values():
            child.kill()


def clean_tree() -> str:
    """HEAD's tree when git shows no tracked or untracked change in the checkout, else ''."""
    ok, status = _git_in_root("status", "--porcelain")
    if not ok or status:
        return ""
    ok, tree = _git_in_root("rev-parse", "HEAD^{tree}")
    return tree if ok else ""


def record_clean_pass(tree_before: str) -> None:
    """Record a full clean pass for bin/config-land-check.py through its own writer (one format)."""
    if not tree_before or clean_tree() != tree_before:
        return
    import importlib.util
    spec = importlib.util.spec_from_file_location("config_land_check", ROOT / "bin" / "config-land-check.py")
    try:
        land = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(land)
        land.record_suite_pass(str(ROOT), tree_before, "config-contract.test.py")
        print(f"recorded a clean full pass for tree {tree_before[:12]}")
    except (Exception, SystemExit) as e:  # noqa: BLE001  a missing record only costs a rerun
        print(f"note: could not record the pass for tree {tree_before[:12]}: {e}", file=sys.stderr)


def host_platform():
    """The one host probe, bin/host_platform.py, loaded as a module."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("host_platform", ROOT / "bin/host_platform.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_remote_box_one_root_script_covers_every_capability() -> None:
    import tempfile
    sudo = read("dotfiles/remote-box-sudo.sh")
    caps = re.findall(r"^# cap: ([\w-]+)$", sudo, re.M)
    want = ["reboot-permission", "tailnet", "boot-services", "apt-tools", "browser-deps", "launchers", "never-sleep", "console-password", "screen-off",
            "performance", "docker", "docker-memory-cap", "groups", "android-libs", "user-manager"]
    check(caps == want, f"remote-box-sudo.sh must carry one `# cap:` section per capability, in order: {want}; got {caps}")
    check(caps and caps[-1] == "user-manager" and 'systemctl restart "user@$(id -u).service"' in sudo,
          "remote-box-sudo.sh must end by restarting the user manager after a group change.")
    for cmd in ("powerprofilesctl set", "usermod", "systemctl restart docker", "apt-get install"):
        bare = [l for l in sudo.splitlines() if cmd in l and not l.lstrip().startswith("#") and "sudo" not in l]
        check(not bare, f"remote-box-sudo.sh runs `{cmd}` without sudo: {bare}")
    pre = read("bin/remote-box-preflight.sh")
    check("sha256sum -c" in pre and "Simon's line" in pre,
          "remote-box-preflight.sh must print Simon's one checksum-pinned ssh -t line.")
    check('remote-box-root-check-v1' in sudo and 'check_root_setup; exit' in sudo
          and sudo.index('check_root_setup; exit') < sudo.index('\nsudo -v'),
          "The read-only root-setup audit must exit before the first sudo invocation.")
    check(sudo.index('# cap: reboot-permission') < sudo.index('# cap: apt-tools')
          and '/etc/sudoers.d/90-agent-reboot' in sudo and 'NOPASSWD: /usr/bin/systemctl reboot' in sudo,
          'The explicitly authorized exact reboot rule must be installed at the start of one-time setup.')
    launcher = sudo.split('# cap: launchers', 1)[1].split('# cap: never-sleep', 1)[0]
    check('exec "$HOME/.agents/bin/codex-launch.py"' in launcher and 'export AGENT_CODEX_BIN' not in launcher
          and 'AGENT_CODEX_WRAPPER_BIN="$0"' in launcher,
          'The root Codex entry must delegate native discovery without a versioned runtime pin')
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory)
        calls = temp / 'calls'
        stub = temp / 'ssh'
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$ROOT_CHECK_CALLS"\n'
                        'case "$*" in *"hostname -s"*) echo box;; *"remote-box-root-check-v1"*) exit 0;; '
                        '*"sudo -n -l"*|*"command -v rg"*) exit 0;; '
                        '*) echo "unexpected privileged probe" >&2; exit 90;; esac\n')
        stub.chmod(0o755)
        outcome = run(['bash', str(ROOT / 'bin/remote-box-preflight.sh'), 'u@box'],
                      env={**os.environ, 'REMOTE_BOX_SSH': str(stub), 'ROOT_CHECK_CALLS': str(calls)})
        check(outcome.returncode == 0 and 'root setup already complete' in outcome.stdout
              and "Simon's line" not in outcome.stdout and 'sudo -n true' not in calls.read_text()
              and 'sudo -n -l' not in calls.read_text(),
              f"A provisioned box must never re-ask for sudo: {outcome.stdout!r} {outcome.stderr!r}")
        stub.write_text('#!/bin/sh\ncase "$*" in *"hostname -s"*) echo box;; '
                        '*"remote-box-root-check-v1"*|*"command -v rg"*) exit 0;; *) exit 1;; esac\n')
        no_reboot = run(['bash', str(ROOT / 'bin/remote-box-preflight.sh'), 'u@box', '--startup-risk'],
                        env={**os.environ, 'REMOTE_BOX_SSH': str(stub)})
        check('reboot permission only' in no_reboot.stdout and '--enable-agent-reboot' in no_reboot.stdout
              and 'sha256sum -c --quiet && bash dotfiles/remote-box-sudo.sh &&' not in no_reboot.stdout,
              'An otherwise provisioned box must front-load only its missing exact reboot permission')
        stub.write_text('#!/bin/sh\ncase "$*" in *"hostname -s"*) echo box;; *) exit 1;; esac\n')
        bootstrap = run(['bash', str(ROOT / 'bin/remote-box-preflight.sh'), 'u@box'],
                        env={**os.environ, 'REMOTE_BOX_SSH': str(stub)})
        check('sudo needs his password' in bootstrap.stdout and 'sha256sum -c --quiet' in bootstrap.stdout,
              "An unprovisioned box must retain the human-only checksum-pinned root bootstrap.")
        denied = temp / 'sudo'
        invoked = temp / 'sudo-called'
        denied.write_text('#!/bin/sh\ntouch "$ROOT_CHECK_SUDO_CALLED"\nexit 90\n')
        denied.chmod(0o755)
        # The audit is read-only, but even its status read belongs to this synthetic host, not
        # the developer's real Tailscale daemon. Reuse this fake for the lifecycle cases below.
        fake_tailscale = temp / 'tailscale'
        fake_tailscale.write_text('#!/bin/sh\nprintf \'{"BackendState":"%s"}\\n\' "${ROOT_CHECK_TAILNET_STATE:-Running}"\n')
        fake_tailscale.chmod(0o755)
        audit = run(['bash', str(ROOT / 'dotfiles/remote-box-sudo.sh'), '--check'],
                    env={**os.environ, 'PATH': str(temp) + ':' + os.environ['PATH'],
                         'ROOT_CHECK_SUDO_CALLED': str(invoked)})
        check(audit.returncode in (0, 1) and not invoked.exists(),
              f"Root setup --check must be unprivileged even on an incomplete host: {audit.stderr!r}")
        # Execute installation-only mode with every privileged filesystem operation remapped into this
        # fixture. A real visudo parses the candidate; no sudo command or system action reaches the host.
        policy_root = temp / 'policies'
        policy_root.mkdir()
        policy_log = temp / 'sudo-actions'
        fake_id = temp / 'id'
        fake_id.write_text('#!/bin/sh\nprintf "%s\\n" "${ROOT_CHECK_USER:-fixture}"\n')
        fake_id.chmod(0o755)
        fake_sudo = temp / 'sudo'
        fake_sudo.write_text('''#!/usr/bin/env python3
import json, os, pathlib, shutil, subprocess, sys
a=sys.argv[1:]
root=pathlib.Path(os.environ['ROOT_CHECK_POLICY_ROOT'])
with open(os.environ['ROOT_CHECK_POLICY_LOG'], 'a') as f: f.write(json.dumps(a)+'\\n')
def local(value):
    prefix='/etc/sudoers.d/'
    if value.startswith(prefix): return str(root/value[len(prefix):])
    return value
if a == ['-v']: sys.exit(0)
if a and a[0] in ('tailscale','systemctl') and os.environ.get('ROOT_CHECK_ALLOW_TAILNET')=='1':
    assert a in (['systemctl','enable','--now','tailscaled'], ['tailscale','set','--ssh=false'], ['tailscale','up']), a
    sys.exit(0)
if a and a[0]=='install':
    assert a[1:7]==['-o','root','-g','root','-m','0440'], a
    shutil.copyfile(a[-2],local(a[-1])); os.chmod(local(a[-1]),0o440)
elif a and a[0]=='/usr/sbin/visudo':
    if a[1:]==['-c'] and os.environ.get('ROOT_CHECK_BAD_FULL_POLICY')=='1': sys.exit(1)
    target=local(a[-1]) if a[1:3]==['-c','-f'] else str(root/'90-agent-reboot')
    parsed=subprocess.run([os.environ['ROOT_CHECK_VISUDO'],'-c','-f',target],capture_output=True,text=True)
    sys.stderr.write(parsed.stderr); sys.stdout.write(parsed.stdout); sys.exit(parsed.returncode)
elif a and a[0]=='cp': shutil.copy2(local(a[-2]),local(a[-1]))
elif a and a[0]=='cmp': sys.exit(0 if pathlib.Path(local(a[-2])).read_bytes()==pathlib.Path(local(a[-1])).read_bytes() else 1)
elif a and a[0]=='mv': shutil.move(local(a[-2]),local(a[-1]))
elif a and a[0]=='rm':
    for p in a[1:]:
        if p!='-f': pathlib.Path(local(p)).unlink(missing_ok=True)
else: raise SystemExit('unexpected privileged action: '+str(a))
''')
        fake_sudo.chmod(0o755)
        visudo = shutil.which('visudo') or '/usr/sbin/visudo'
        policy_env = {**os.environ, 'PATH': str(temp) + ':' + os.environ['PATH'],
                      'AGENT_HOME': str(ROOT), 'ROOT_CHECK_POLICY_ROOT': str(policy_root),
                      'ROOT_CHECK_POLICY_LOG': str(policy_log), 'ROOT_CHECK_VISUDO': visudo}
        installer = temp / 'root-installer.sh'
        # Namespace the unprivileged file-existence checks as well as sudo's writes. Production paths
        # remain fixed; the fixture copy alone points at its private directory.
        installer.write_text(sudo.replace('reboot_rule=/etc/sudoers.d/90-agent-reboot',
                                         'reboot_rule="$ROOT_CHECK_POLICY_ROOT/90-agent-reboot"')
                             .replace('reboot_candidate="/etc/sudoers.d/.90-agent-reboot.$$"',
                                      'reboot_candidate="$ROOT_CHECK_POLICY_ROOT/.90-agent-reboot.$$"'))
        install = run(['bash', str(installer), '--enable-agent-reboot'], env=policy_env)
        rule = policy_root / '90-agent-reboot'
        wanted = 'fixture ALL=(root) NOPASSWD: /usr/bin/systemctl reboot\n'
        check(install.returncode == 0 and rule.is_file() and rule.read_text() == wanted,
              'Reboot-only installer did not publish exactly the authorized command: '+install.stdout+install.stderr)
        if rule.exists():
            check(rule.stat().st_mode & 0o777 == 0o440, 'Reboot sudoers mode must be 0440')
        else:
            return
        actions = [json.loads(line) for line in policy_log.read_text().splitlines()]
        check(['/usr/sbin/visudo', '-c'] in actions
              and any(a[:3] == ['/usr/sbin/visudo', '-c', '-f'] for a in actions),
              'Reboot installer must validate both candidate and full policy')
        check(all(a[0] in ('-v','install','/usr/sbin/visudo','cp','cmp','mv','rm') for a in actions),
              'Reboot-only mode ran packages, services or a reboot')
        # Exact argument matching is the sudo policy boundary: no wildcard, omitted arguments or shell.
        command = wanted.split('NOPASSWD: ',1)[1].strip()
        check(command == '/usr/bin/systemctl reboot' and all(value != command for value in (
              '/usr/bin/systemctl reboot --force', '/usr/bin/systemctl restart docker', '/bin/sh', '/usr/bin/apt-get update')),
              'Reboot rule widened command/argument authority')
        prior_policy = wanted
        rule.chmod(0o600)
        rule.write_text(prior_policy)
        rule.chmod(0o440)
        rollback = run(['bash', str(installer), '--enable-agent-reboot'],
                       env={**policy_env, 'ROOT_CHECK_BAD_FULL_POLICY': '1'})
        check(rollback.returncode != 0 and rule.read_text() == prior_policy,
              'Failed full policy validation must restore the previous rule')
        rejected = run(['bash', str(installer), '--enable-agent-reboot'],
                       env={**policy_env, 'ROOT_CHECK_USER': 'fixture ALL=ALL'})
        check(rejected.returncode != 0 and rule.read_text() == prior_policy,
              'Unsafe username text must not enter a sudoers rule')
        rule.chmod(0o600)
        rule.write_text('fixture ALL=(root) /usr/bin/true\n')
        rule.chmod(0o440)
        custom = run(['bash', str(installer), '--enable-agent-reboot'], env=policy_env)
        check(custom.returncode != 0 and rule.read_text() == 'fixture ALL=(root) /usr/bin/true\n',
              'A pre-existing custom sudoers policy must not be rewritten')
        fake_hostname = temp / 'hostname'
        fake_hostname.write_text('#!/bin/sh\necho fixture\n')
        fake_hostname.chmod(0o755)
        policy_log.write_text('')
        ordinary = run(['bash', str(installer)], env=policy_env)
        defaults = [json.loads(line) for line in policy_log.read_text().splitlines()]
        check(ordinary.returncode != 0 and all(a[0] not in ('install','/usr/sbin/visudo') for a in defaults),
              'Default safe-host bootstrap must not install a reboot grant without the affected capability selection')
        tailnet = temp / 'tailnet.sh'
        tailnet.write_text('set -euo pipefail\n' + sudo.split('# cap: tailnet\n', 1)[1].split('# cap: boot-services', 1)[0])
        for state in ('Running', 'Stopped', 'Starting', 'NeedsLogin', 'NeedsMachineAuth', 'NoState', 'Unknown'):
            policy_log.write_text('')
            joined = run(['bash', str(tailnet)], env={**policy_env, 'ROOT_CHECK_ALLOW_TAILNET':'1',
                                                     'ROOT_CHECK_TAILNET_STATE':state})
            actions = [json.loads(line) for line in policy_log.read_text().splitlines()]
            expected = [['systemctl','enable','--now','tailscaled']]
            if state != 'Unknown': expected += [['tailscale','set','--ssh=false']]
            if state not in ('Running','Unknown'): expected += [['tailscale','up']]
            check((joined.returncode == 0) == (state != 'Unknown') and actions == expected,
                  'Tailnet state '+state+' must preserve preferences, disable Tailscale SSH and reject unknown state: '+joined.stderr)
        startup_home = temp / 'startup-home'
        (startup_home / '.local/bin').mkdir(parents=True)
        native_hc = startup_home / '.local/bin/hc'
        native_hc.write_text('#!/bin/sh\nexit 0\n')
        native_hc.chmod(0o755)
        systemctl_log = temp / 'systemctl-calls'
        fake_systemctl = temp / 'systemctl'
        fake_systemctl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$ROOT_CHECK_SYSTEMCTL_LOG"\n')
        fake_systemctl.chmod(0o755)
        startup_bin = temp / 'startup-bin'
        startup_bin.mkdir()
        for name, body in (('uname', 'echo "${ROOT_CHECK_OS:-Linux}"'), ('plutil', 'exit 0'),
                           ('launchctl', 'printf "%s\\n" "$*" >> "$ROOT_CHECK_SYSTEMCTL_LOG"')):
            (startup_bin / name).write_text('#!/bin/sh\n' + body + '\n')
            (startup_bin / name).chmod(0o755)
        startup_env = {**policy_env, 'HOME': str(startup_home), 'ROOT_CHECK_SYSTEMCTL_LOG': str(systemctl_log),
                       'PATH': str(startup_bin) + os.pathsep + policy_env['PATH']}
        startup = run(['bash', str(ROOT / 'dotfiles/herdr-startup.sh')], env=startup_env)
        unit = (startup_home / '.config/systemd/user/agents-herdr-start.service').read_text()
        # A boot user manager has no interactive shell setup. Exercise only command lookup, not
        # real CLIs or a service: stable user links must work from the unit's own explicit PATH.
        pinned = startup_home / 'pinned-node/bin'
        pinned.mkdir(parents=True)
        for name in ('node','npm','npx','bun','bunx'):
            native = pinned / name
            reply = ('$ROOT_CHECK_NODE_EXEC' if name=='node' else '$ROOT_CHECK_NPM_PREFIX')
            native.write_text('#!/bin/sh\nprintf "%s\\n" "'+reply+'"\n' if name in ('node','npm') else '#!/bin/sh\nexit 0\n')
            native.chmod(0o755)
        # Execute the actual bootstrap link recipe using only fixture CLIs, then prove links point
        # at the selected installation rather than a different/mutable default alias.
        userspace = read('dotfiles/remote-box-userspace.sh')
        links = userspace.split('node_exec=',1)[1].split('# Deno',1)[0]
        bun_link = 'npm_bin='+userspace.split('npm_bin=',1)[1].split('npx -y playwright',1)[0]
        linked = run(['/bin/sh','-c','set -e\nnode_exec='+links+'\n'+bun_link],env={
            'HOME':str(startup_home),'PATH':str(pinned)+os.pathsep+os.defpath,
            'ROOT_CHECK_NODE_EXEC':str(pinned/'node'),'ROOT_CHECK_NPM_PREFIX':str(pinned.parent)})
        check(linked.returncode==0 and all((startup_home/'.local/bin'/name).resolve()==(pinned/name).resolve()
              for name in ('node','npm','npx','bun','bunx')),
              'Bootstrap links must retain the selected installation for node/npm/npx and expose global Bun: '+linked.stderr)
        for folder,name in (('.cargo/bin','cargo'),('.deno/bin','deno')):
            native = startup_home / folder / name
            native.parent.mkdir(parents=True,exist_ok=True)
            native.write_text('#!/bin/sh\nexit 0\n'); native.chmod(0o755)
        lookup = 'set -e; for b in node npm npx bun bunx hc deno cargo; do command -v "$b"; done'
        minimal = run(['/bin/sh','-c',lookup],env={'HOME':str(startup_home),'PATH':str(temp/'empty-system-path')})
        check(minimal.returncode != 0, 'Minimal boot environment control unexpectedly found user runtimes')
        path_match = re.search(r'^Environment="PATH=([^"\n]+)"$',unit,re.M)
        unit_path = path_match.group(1).replace('%h',str(startup_home)) if path_match else ''
        boot = run(['/bin/sh','-c',lookup],env={'HOME':str(startup_home),'PATH':unit_path})
        wanted_paths = [str(startup_home/folder/name) for folder,name in (
            ('.local/bin','node'),('.local/bin','npm'),('.local/bin','npx'),('.local/bin','bun'),('.local/bin','bunx'),('.local/bin','hc'),
            ('.deno/bin','deno'),('.cargo/bin','cargo'))]
        check(bool(path_match) and boot.returncode == 0 and boot.stdout.splitlines() == wanted_paths
              and 'fnm/aliases/default' not in unit_path,
              'Native boot startup must supply stable user runtimes without shell profiles or a mutable fnm-default PATH')
        check(startup.returncode == 0 and systemctl_log.read_text().splitlines() == [
              '--user daemon-reload', '--user enable --now agents-herdr-start.service']
              and 'Type=oneshot' in unit and 'ExecStart=%h/.local/bin/hc server start' in unit
              and 'RemainAfterExit=yes' in unit and 'WantedBy=default.target' in unit and 'Restart=' not in unit,
              'User startup must trigger native Herdr only, without root, serve loop or restart ownership')
        # A Mac given to agents gets one LaunchAgent that runs once at login; the config's home machine, his own Mac, never does.
        who = temp / 'identity.json'
        entry = startup_home / 'Library/LaunchAgents/dev.dotagents.herdr-core.plist'
        mac_env = {**startup_env, 'ROOT_CHECK_OS': 'Darwin', 'AGENT_HOME': str(ROOT), 'AGENT_IDENTITY_FILE': str(who)}
        import socket
        systemctl_log.write_text('')
        who.write_text(json.dumps({'configHomeHost': socket.gethostname().split('.')[0]}))
        at_home = run(['bash', str(ROOT / 'dotfiles/herdr-startup.sh')], env=mac_env)
        check(at_home.returncode != 0 and not entry.exists() and not systemctl_log.read_text(),
              'The home Mac must get no start entry: ' + at_home.stdout + at_home.stderr)
        who.write_text(json.dumps({'configHomeHost': 'another-mac'}))
        on_mini = run(['bash', str(ROOT / 'dotfiles/herdr-startup.sh')], env=mac_env)
        import plistlib
        started = plistlib.loads(entry.read_bytes()) if entry.exists() else {}
        user = 'gui/fixture'  # the fake `id` above
        check(on_mini.returncode == 0 and started.get('RunAtLoad') is True and started.get('AbandonProcessGroup') is True
              and started.get('ProgramArguments', [''])[-1] == 'exec "$HOME/.local/bin/hc" server start'
              and not {'KeepAlive', 'StartInterval', 'StartCalendarInterval'} & set(started)
              and systemctl_log.read_text().splitlines() == [user.join(('bootout ', '/dev.dotagents.herdr-core')),
                                                             f'bootstrap {user} {entry}'],
              'A Mac for agents must start the native core once at login and keep nothing alive: ' + on_mini.stdout + on_mini.stderr)
        native_hc.unlink()
        missing_hc = run(['bash', str(ROOT / 'dotfiles/herdr-startup.sh')], env=startup_env)
        check(missing_hc.returncode != 0 and 'install native hc first' in missing_hc.stderr,
              'Missing native hc must fail with a setup step, not silently install a different daemon')


def check_remote_box_setup_is_three_scripts_and_two_lines() -> None:
    import tempfile
    scripts = ["bin/remote-box-preflight.sh", "dotfiles/remote-box-userspace.sh",
               "dotfiles/remote-box-sudo.sh", "dotfiles/mac-worker-userspace.sh"]
    for rel in scripts:
        check((ROOT / rel).exists(), f"{rel} is missing.")
        if (ROOT / rel).exists():
            check(run(["bash", "-n", str(ROOT / rel)]).returncode == 0, f"{rel} fails bash -n.")
    pre = read("bin/remote-box-preflight.sh")
    check("ssh-keygen -R $host" in pre and re.search(r">>?\s*\S*\.ssh", pre) is None,
          "remote-box-preflight.sh must print the ssh-keygen -R fix and never write ~/.ssh.")
    with tempfile.TemporaryDirectory() as d:
        stub = Path(d) / "ssh"
        stub.write_text("#!/bin/sh\necho '@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@' >&2\nexit 255\n")
        stub.chmod(0o755)
        r = run(["bash", str(ROOT / "bin/remote-box-preflight.sh"), "u@10.9.9.9"],
                env={**os.environ, "REMOTE_BOX_SSH": str(stub)})
        check(r.returncode == 1 and "ssh-keygen -R 10.9.9.9" in r.stdout,
              f"a changed host key must print the ssh-keygen -R fix and exit 1; got {r.returncode}: {r.stdout!r}")
    user = read("dotfiles/remote-box-userspace.sh")
    check('UV_INSTALL_DIR="$HOME/.local/bin"' in user and 'UV_NO_MODIFY_PATH=1' in user
          and 'uv run --no-project --with "playwright==$playwright_version"' in user
          and 'command -v rg' in user and 'sha256sum --check --strict "$rg_archive.sha256"' in user,
          'Remote user-space bootstrap must provide Python browser coverage and verified rg without sudo.')
    fnm_at = user.find("fnm env --shell bash)\"'")
    usr_at = user.find("export PATH=\"/usr/local/bin:$PATH\"")
    check(0 <= fnm_at < usr_at, "remote-box-userspace.sh's PATH block must put /usr/local/bin first AFTER fnm env.")
    check('node -p process.execPath' in user and 'ln -sf "$node_bin/$b"' in user
          and 'npm_bin="$(npm prefix -g)/bin"' in user and 'for b in bun bunx' in user,
          'Native runtime links must retain the installed repo pin and expose existing Bun/bunx on the boot PATH')
    for part in ("bin/machine_onboard.test.py", "bin/machine_prove.test.py", "bin/run_there.test.py", "bin/machine_copy.test.py"):
        result = run([sys.executable, str(ROOT / part)])
        check(result.returncode == 0, f"{part} failed:\n" + result.stderr[-3000:])
    check("mac-worker-userspace.sh" in user and "shasum -a 256 -c" in read("dotfiles/mac-worker-userspace.sh"),
          "A Mac given to agents must get its programs from the same command, each checked against its checksum.")
    sudo = read("dotfiles/remote-box-sudo.sh")
    for key in ("HandleSuspendKey=ignore", "HandleSuspendKeyLongPress=ignore", "HandleHibernateKey=ignore",
                "HandleLidSwitch=ignore", "HandleLidSwitchExternalPower=ignore",
                "HandleLidSwitchDocked=ignore", "IdleAction=ignore",
                "mask sleep.target suspend.target hibernate.target hybrid-sleep.target", "consoleblank=60"):
        check(key in sudo, f"remote-box-sudo.sh must keep the box awake: {key} is missing.")
    for key in ("/etc/profile.d/99-console-tmout.sh", "readonly TMOUT=60", "/dev/tty[0-9]*", "loginctl terminate-session",
                "getty@tty1.service.d/90-blank.conf", "setterm --term linux --blank 1 --powerdown 1", "kernel.printk = 3 4 1 3"):
        check(key in sudo, f"remote-box-sudo.sh must make a woken console ask for a password: {key} is missing.")
    check("systemctl restart systemd-logind" not in sudo,
          "remote-box-sudo.sh must reload logind to apply the drop-in, not restart it.")
    tps = read("bin/install-third-party-skills.sh")
    check("--setup-gstack" in tps and "checkout -- \"$settings\"" in tps,
          "install-third-party-skills.sh --setup-gstack must restore the tracked settings.json.")


def check_remote_box_runs_docker_and_android() -> None:
    sudo = read("dotfiles/remote-box-sudo.sh")
    for key in ("https://download.docker.com/linux/ubuntu", "docker-ce ", "docker-cap.slice", "MemoryMax=55%%",
                '"cgroup-parent": "docker-cap.slice"', "usermod -aG docker,kvm", "hello-world"):
        check(key in sudo, f"remote-box-sudo.sh must install capped Docker and the kvm group: {key} is missing.")
    user = read("dotfiles/remote-box-userspace.sh")
    for key in ("android/gradlew", "REMOTE_BOX_ANDROID", "api.adoptium.net", "sha256sum --check",
                "repository2-3.xml", "sha1sum --check", "avdmanager", "-n agent"):
        check(key in user, f"remote-box-userspace.sh must install the JDK and Android SDK: {key} is missing.")


def check_remote_box_docker_ports_stay_off_public_interfaces() -> None:
    fw = read("dotfiles/agents-docker-firewall.sh")
    for key in ("DOCKER-USER", "--ctstate RELATED,ESTABLISHED -j RETURN", "-i lo -j RETURN",
                "-i tailscale0 -j RETURN", "-i br-+ -j RETURN", "-o docker0 -j DROP", "-o br-+ -j DROP",
                "ip6tables", "remove)", "no DOCKER-USER chain"):
        check(key in fw, f"agents-docker-firewall.sh must keep published ports off public interfaces: {key} is missing.")
    code = "\n".join(l for l in fw.splitlines() if not l.lstrip().startswith("#"))
    check(" INPUT" not in code and "ufw" not in code,
          "agents-docker-firewall.sh must never touch INPUT or ufw (SSH lives there).")
    check("ensure)" in fw and "present" in fw and "applied" in fw,
          "agents-docker-firewall.sh must have an idempotent ensure mode that reports present or applied.")
    check(not (ROOT / "dotfiles/agents-docker-firewall.service").exists()
          and "agents-docker-firewall" not in read("dotfiles/remote-box-sudo.sh"),
          "The Docker firewall must run from the existing hourly tick, never a unit or a root-script install.")
    reaper = read("bin/session-reaper.py")
    tick = reaper.split("def tick(", 1)[-1].split("\ndef ", 1)[0]
    check('"sudo", "-n", "bash", str(FIREWALL), "ensure"' in reaper and "docker_firewall(" in tick,
          "The reaper tick must run the firewall's ensure with sudo -n on every tick.")
    check("docker firewall: without passwordless sudo" in read("bin/session-reaper.test.py"),
          "bin/session-reaper.test.py (run by session-cleanup-learns-first) must prove the tick's firewall step.")
    ref = read("references/remote-machine-setup.md")
    sec = ref.split("## 7 · Verify before calling it ready", 1)[-1]
    check("DOCKER-USER" in ref and "agents-docker-firewall.sh remove" in ref and "AGENT_DOCKER_FIREWALL=off" in ref,
          "references/remote-machine-setup.md must state the DOCKER-USER rule and its rollback.")
    check("7d." in sec and "tailnet ip" in sec and "public or LAN ip" in sec,
          "§ 7 row 7d must probe loopback, tailnet and the public or LAN address.")


def check_host_platform_gates_native_only_work() -> None:
    for name in ("bin/host_platform.test.py", "bin/provider_hostinger.test.py"):
        result = run([sys.executable, str(ROOT / name)])
        check(result.returncode == 0, name + " failed:\n" + result.stdout[-1500:] + result.stderr[-1500:])
    probe = host_platform()
    for cid, cap in REQUIRES.items():
        check(cid in CRITERION_IDS, f"REQUIRES names {cid}, which is no criterion")
        check(cap in probe.REASONS, f"REQUIRES gives {cid} the unknown capability {cap}")
    sweep = (ROOT / "hooks/port-registry-sweep.sh").read_text()
    check("bin/host_platform.py" in sweep and "has ios-simulator" in sweep and "Mac host" in sweep,
          "The SessionStart capacity note must read bin/host_platform.py and send iOS work to a Mac host")


AFFECTED_ALWAYS = ("landing-runs-every-test-file", "structure", "skills-frontmatter", "repro-readme",  # read many files at once
                   "naming-no-pre-dotagents-names")  # scans every tracked file (the fix for 68975b1f, reverted 7329bdc1)
GUARDS = (  # whatever a change touches: merge words, messages, access, secrets, spend, others' work and the nightly run's own check
    "consolidation-closes-originals-and-transfers-orders", "pr-landing-gate-refuses-missing-rows",
    "session-state-parts-pass-their-own-tests", "outbound-message-guard-caps-messages-to-others", "codex-subscription-only-inference",
    "secret-echo-guard-denies-printed-credentials-both-ways", "process-kill-guard-denies-pattern-kills-both-ways",
    "bash-guards-run-from-one-start", "command-guards-pass-their-own-tests", "repository-safety-parts-pass-their-own-tests",
    "config-parts-prove-their-outcome", "broker-task-runner-keeps-boundary", "monitoring-only-class-holds",
    "kpi-default-builds-and-asks-only-the-human-step", "secrets-no-credential-material-tracked",
    "config-db-keeps-profiles-apart-and-loses-no-write")
TEST_FILE_RE = re.compile(r"[\w./-]+\.test\.(?:py|sh)")
SHARED_NAMES = {"SKILL.md", "README.md", "plugin.json"}


def suite_before() -> str | None:
    """This file as it stands on main where this branch left it (or on the commit a landing names), or None when Git can't say."""
    path = Path(__file__).resolve()
    for main in (os.environ.get("AGENT_CONFIG_SUITE_BEFORE") or "origin/main", "main"):
        base = subprocess.run(["git", "-C", str(path.parent), "merge-base", "HEAD", main], capture_output=True, text=True)
        if base.returncode == 0 and base.stdout.strip():
            old = subprocess.run(["git", "-C", str(path.parent), "show", f"{base.stdout.strip()}:./{path.name}"], capture_output=True, text=True)
            return old.stdout if old.returncode == 0 else None
    return None


def _suite_parts(text: str) -> tuple:
    """({name: its source}, {criterion: its statement}, {name: the names it uses}) of a suite file; a line without a name has the key ''."""
    parts, uses, rows = {}, {}, {}
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        else:
            targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
            names = [t.id for t in targets if isinstance(t, ast.Name)] or [""]
        if names == ["CRITERIA"]:
            rows = {row.elts[0].value: ast.dump(row.elts[1]) for row in node.value.elts}
            parts["CRITERIA"], uses["CRITERIA"] = " ".join(sorted(rows)), set()  # a check that reads the whole list cares which ids are in it
            continue
        for name in names:
            parts[name] = parts.get(name, "") + ast.dump(node)
            uses[name] = uses.get(name, set()) | {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    return parts, rows, uses


def changed_checks(checks: dict, before: str | None, now: str | None = None) -> set | None:
    """The criteria whose statement, check or helper differs from the suite file `before`; None means every one: the old file is
    unreadable, or the change is in code that runs the suite itself. 28 Dec 2026: four changed lines ran all 187 before a landing."""
    try:
        old, old_rows, _ = _suite_parts(before)
        new, rows, uses = _suite_parts(Path(__file__).read_text(encoding="utf-8") if now is None else now)
    except (SyntaxError, TypeError, ValueError, AttributeError, IndexError):
        return None
    changed = {n for n in set(old) | set(new) if old.get(n) != new.get(n)} - {"CRITERIA"}
    def reach(name: str) -> set:
        seen, todo = set(), [name]
        while todo:
            n = todo.pop()
            if n not in seen:
                seen.add(n)
                todo += [u for u in uses.get(n, ()) if u in uses or u in changed]  # a removed helper still has its callers
        return seen
    by_check = {cid: reach("check_" + cid.replace("-", "_")) for cid in rows}
    if "" in changed or changed & (reach("main") | reach("")) or changed - set().union(*by_check.values()) - (set(old) - set(new)):
        return None
    if old["CRITERIA"] != new["CRITERIA"]:
        changed.add("CRITERIA")
    return {cid for cid in rows if rows[cid] != old_rows.get(cid) or by_check[cid] & changed}


def affected_criteria(files: list[str], checks: dict) -> list:
    """The criteria a change to `files` can break, for the pre-land run (test impact analysis, as Google TAP and
    `nx affected` select tests by what changed): each criterion whose check names a changed file by path,
    basename or stem, plus AFFECTED_ALWAYS. A change to this suite adds the criteria whose own code changed, and runs
    every criterion when shared running code changed (changed_checks). The full suite runs
    after the landing (bin/config-land-check.py --post-merge), so a missed indirect dependency is still caught."""
    if any(f.endswith("hooks/config-contract.test.py") for f in files):
        own = changed_checks(checks, suite_before())
        if own is None:
            return list(CRITERIA)
    else:
        own = set()
    tokens, always = set(), set(AFFECTED_ALWAYS)
    for f in files:
        p = Path(f)
        tokens.add(f)
        if p.name in SHARED_NAMES:  # many files share this name: match the file's own path and owner only
            if p.parent.name:
                tokens.add(p.parent.name)
            if p.name == "SKILL.md":
                always.add("routing-every-skill")
            continue
        tokens.add(p.name)
        if len(p.stem) >= 5:
            tokens.add(p.stem)
    chosen, names = [], {Path(f).name for f in files} - set(SHARED_NAMES)
    for cid, statement in CRITERIA:
        fn = checks.get(cid.replace("-", "_"))
        try:
            src = inspect.getsource(fn) if fn else ""
        except (OSError, TypeError):
            src = ""
        if cid in own or any(a in cid for a in always) or any(t in src or t in statement for t in tokens):
            chosen.append((cid, statement))
        elif any(t in _run_test_text(src) for t in tokens):  # a module a run test copies into its fixture
            chosen.append((cid, statement))
        elif _started_programs(src) & names:  # a program the tested module starts, which its test never names
            chosen.append((cid, statement))
    return chosen


def own_criteria(files: list[str], checks: dict) -> list:
    """The criteria that run a changed file's own test, whose own code changed or that read many files at once, and the guards'."""
    tests = {t for f in map(Path, files) for t in ((f.name,) if TEST_FILE_RE.fullmatch(f.name) else (f.stem + ".test.py", f.stem + ".test.sh"))}
    own = changed_checks(checks, suite_before()) or set() if any(f.endswith("hooks/config-contract.test.py") for f in files) else set()
    return [cid for cid in CRITERION_IDS if cid in own or cid in GUARDS or any(a in cid for a in AFFECTED_ALWAYS)
            or tests & {Path(t).name for t in TEST_FILE_RE.findall(inspect.getsource(checks[cid.replace("-", "_")]))}]


def _run_test_text(src: str) -> str:
    """The text of each *.test.py/.test.sh a criterion's check names, so a module those tests copy into a temp
    fixture (shutil.copy2(SOURCE / '<module>')) selects the criterion (the fix for f8664eff, reverted 68be623c)."""
    out = []
    for name in set(TEST_FILE_RE.findall(src)):
        for base in (ROOT / "bin", ROOT / "hooks", ROOT):
            f = base / Path(name).name
            if f.is_file():
                out.append(f.read_text(errors="replace"))
                break
    return "\n".join(out)


def _started_programs(src: str) -> set:
    """The quoted script names inside the modules a criterion's tests cover (bin/<x>.py beside bin/<x>.test.py):
    one level, whole file names only (the fix for ef354a64, reverted by 304487f7: obligations.py starts
    session-reaper.py, and only the full run after the landing noticed)."""
    started = set()
    for name in set(TEST_FILE_RE.findall(src)):
        for folder in ("bin", "hooks"):
            module = ROOT / folder / re.sub(r"\.test\.(py|sh)$", r".\1", Path(name).name)
            if module.is_file():
                started |= set(re.findall(r"""["'/]([\w-]+\.(?:py|sh))["']""", module.read_text(errors="replace")))
    return started


def select_criteria(only: list[str], last_failed: bool, cache: Path) -> tuple[list, str]:
    """The criteria to run and a one-line note on why: --last-failed (all when none are recorded),
    narrowed by any --only substrings."""
    chosen, why = list(CRITERIA), ""
    if last_failed:
        recorded = set(read_last_failed(cache))
        if recorded:
            chosen = [c for c in chosen if c[0] in recorded]
            why = f"--last-failed: {len(chosen)} recorded failure(s)"
        else:
            why = "--last-failed: no recorded failures, running every criterion"
    if only:
        chosen = [c for c in chosen if any(o in c[0] for o in only)]
        why = (why + "; " if why else "") + f"--only {' '.join(only)}"
    return chosen, why


# Dear in the full run and red there only by load: they run before the landing of a change that can break what they cover, not after others.
WITH_THEIR_PART = {"session-performance-and-capacity", "visual-check-passes-its-own-test"}


def is_full_selection(selected, only):
    """Coverage, not an invocation flag, decides whether the clean-tree pass can be reused."""
    return {cid for cid, _ in CRITERIA} - WITH_THEIR_PART <= {cid for cid, _ in selected} and not only


def whole_run_elsewhere() -> str:
    """What a whole run started by hand on the home Mac hears instead. On 31 Dec 2026 one ran there twice at once, 57 and 43 minutes at
    load 84; GitHub's runners need about 5. The lander's own fallback, and a person who means it, set AGENT_CONFIG_SUITE_HERE=1."""
    if sys.platform != "darwin" or os.environ.get("AGENT_CONFIG_SUITE_HERE"):
        return ""
    sys.path.insert(0, str(ROOT / "bin"))
    import config_home
    return "" if not config_home.is_home()[0] else (
        f"not started: the whole suite runs at GitHub, not on this Mac. Commit, then: AGENT_LAND_PRELAND=full python3 "
        f"{ROOT}/bin/config-land-check.py --root {ROOT} --check   (here: --only <criterion>)")


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Config acceptance criteria.")
    ap.add_argument("--only", action="append", default=[], metavar="TEXT",
                    help="run only criteria whose id contains TEXT (repeatable)")
    ap.add_argument("--last-failed", action="store_true",
                    help="run only the criteria the last run recorded as failed (all when none)")
    ap.add_argument("--affected", nargs="+", metavar="FILE",
                    help="run only the criteria a change to these repo-relative files can break (the pre-land run)")
    ap.add_argument("--only-id", action="append", default=[], metavar="ID",
                    help="intersect the selection with these exact criterion IDs (repeatable)")
    ap.add_argument("--selection-json", action="store_true",
                    help="print the catalog and selected IDs without running checks or writing results")
    args = ap.parse_args()
    module = sys.modules[__name__]
    checks = {n[len("check_"):]: fn for n, fn in inspect.getmembers(module, inspect.isfunction)
              if n.startswith("check_")}
    expected = {cid.replace("-", "_") for cid in CRITERION_IDS}

    missing = sorted(expected - set(checks))
    orphan = sorted(set(checks) - expected)
    if missing:
        print("COVERAGE FAILURE — criteria with no check:", file=sys.stderr)
        for m in missing:
            print(f"  - {m.replace('_', '-')}  (add def check_{m}())", file=sys.stderr)
    if orphan:
        print("COVERAGE FAILURE — checks with no criterion:", file=sys.stderr)
        for o in orphan:
            print(f"  - check_{o}  (add it to CRITERIA, or delete it)", file=sys.stderr)
    if missing or orphan:
        return 1

    cache = last_failed_path()
    selected, why = select_criteria(args.only, args.last_failed, cache)
    if args.affected:
        affected = set(affected_criteria(args.affected, checks))
        selected = [c for c in selected if c in affected]
        why = (why + "; " if why else "") + f"--affected {len(args.affected)} file(s)"
    if args.only_id:
        exact = set(args.only_id)
        selected = [c for c in selected if c[0] in exact]
        why = (why + "; " if why else "") + f"--only-id {' '.join(args.only_id)}"
    if not (args.only or args.only_id or args.affected or args.last_failed):
        selected = [c for c in selected if c[0] not in WITH_THEIR_PART]
    if args.selection_json:
        ours = any(f.endswith("hooks/config-contract.test.py") for f in args.affected or [])
        print(json.dumps({"catalog": CRITERION_IDS, "selected": [cid for cid, _ in selected],
                          "own": own_criteria(args.affected or [], checks) + [cid for cid, _ in selected if cid in WITH_THEIR_PART],
                          "running_code_changed": ours and changed_checks(checks, suite_before()) is None}))
        return 0
    if not selected:
        print(f"no criterion matches ({why})", file=sys.stderr)
        return 2
    full = is_full_selection(selected, args.only or args.only_id)
    elsewhere = whole_run_elsewhere() if full else ""
    if elsewhere:
        print(elsewhere, file=sys.stderr)
        return 2
    tree_before = clean_tree() if full else ""
    if why:
        print(f"{why}: {len(selected)} of {len(CRITERIA)} criteria")
    failed_ids: list[str] = []
    load_timeouts: set[str] = set()
    host = host_platform()
    skipped: list[str] = []
    runnable: list[str] = []
    for cid, statement in selected:
        if cid in REQUIRES and not host.has(REQUIRES[cid]):
            skipped.append(cid)
            print(f"SKIP  {cid}: {host.reason(REQUIRES[cid])}")
        else:
            runnable.append(cid)
    statements = dict(selected)
    durations = read_durations(cache)
    jobs = suite_jobs(len(runnable))
    if jobs > 1:
        print(f"running {len(runnable)} criteria on {jobs} workers, slowest first", flush=True)
    seen: dict = {}
    for cid, messages, load, seconds in run_criteria(runnable, checks, jobs, durations):
        seen[cid] = seconds
        if load:
            load_timeouts.add(cid)
        if messages:
            failed_ids.append(cid)
            print(f"FAIL  {cid}\n      {statements[cid]}", file=sys.stderr, flush=True)
            if load:
                print(f"LOAD-TIMEOUT  {cid}", file=sys.stderr, flush=True)
            for msg in messages:
                print("      -> " + "\n         ".join(msg.splitlines()), file=sys.stderr, flush=True)
        else:
            print(f"PASS  {cid}", flush=True)
    write_durations(cache, seen)

    ran = {cid for cid, _ in selected}
    if full:
        write_last_failed(cache, failed_ids)
    else:
        kept = [cid for cid in read_last_failed(cache) if cid not in ran]
        write_last_failed(cache, kept + failed_ids)
    skip_note = f", {len(skipped)} skipped on this host" if skipped else ""
    print(f"\n{len(selected) - len(failed_ids) - len(skipped)} pass / {len(failed_ids)} fail{skip_note} "
          f"({len(selected)} of {len(CRITERIA)} criteria)" if not full else
          f"\n{len(selected) - len(failed_ids) - len(skipped)} pass / {len(failed_ids)} fail{skip_note} "
          f"({len(selected)} criteria)")
    if not failed_ids:
        if full and not skipped:
            record_clean_pass(tree_before)
        return 0
    if set(failed_ids) <= load_timeouts:
        print(f"every failure timed out under load; exit {EXIT_LOAD_TIMEOUT} "
              f"(rerun them with --last-failed)", file=sys.stderr)
        return EXIT_LOAD_TIMEOUT
    return 1


def run_in_background_priority() -> None:
    """Re-exec once under the macOS utility QoS clamp (`taskpolicy -c utility`, scheduler priority 20,
    below a task's 31), so a config check never slows a task's build or test. Children inherit it.
    Background QoS (`taskpolicy -b`, priority 4) starved: a landing got 2.5 CPU seconds in 34 minutes
    under a sustained load near 300 and timed out. AGENT_CONFIG_SUITE_BG=0 runs in the foreground."""
    policy = "/usr/sbin/taskpolicy"
    if os.environ.get("AGENT_CONFIG_SUITE_BG") or not os.access(policy, os.X_OK):
        return
    os.environ["AGENT_CONFIG_SUITE_BG"] = "1"
    _INTAKE_TEMP.cleanup()  # execv skips its finalizer; the re-exec'd run makes its own inside isolated_tmpdir
    os.execv(policy, [policy, "-c", "utility", sys.executable, *sys.argv])


def no_herdr_in(root: str) -> str:
    """A folder for the front of PATH whose `hc` refuses while HOME lies in this run's temp root, and is the real one otherwise.
    The real `hc` starts a server for a home that has none, and no test stops it: 15 stood on the Mac on 25 Dec 2026, one per
    full run since the day before, their folders long gone."""
    folder = os.path.join(root, "no-herdr")
    os.makedirs(folder)
    real = shutil.which("hc") or "false"
    shim = os.path.join(folder, "hc")
    with open(shim, "w") as f:
        f.write('#!/bin/sh\ncase "$HOME/" in %s/*|%s/*) echo "hc: this home is a test\'s; use bin/herdr_fake.py" >&2; exit 1 ;; esac\n'
                'exec %s "$@"\n' % (shlex.quote(root), shlex.quote(os.path.realpath(root)), shlex.quote(real)))
    os.chmod(shim, 0o755)
    return folder


@contextlib.contextmanager
def isolated_tmpdir():
    """One temp root per suite run, removed at the end: every child test and in-process criterion inherits it
    through TMPDIR (Python's tempfile, mktemp), so no test can leave entries in the machine's temp dir (asus
    held 10,354 tmp* dirs from 3 days of runs, 17 Dec 2026). The pytest tmp_path / Bazel TEST_TMPDIR pattern.
    A short base (/tmp) keeps AF_UNIX socket paths under macOS's 104-byte limit."""
    base = "/tmp" if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) else None
    root = tempfile.mkdtemp(prefix="cfgsuite-", dir=base)
    saved = os.environ.get("TMPDIR")
    os.environ.setdefault("AGENT_SUITE_MACHINE_TMP", MACHINE_TMP)  # the macOS re-exec and children keep the cache home
    os.environ["TMPDIR"] = root
    path = os.environ.get("PATH", "")
    os.environ["PATH"] = no_herdr_in(root) + os.pathsep + path
    tempfile.tempdir = None  # re-read TMPDIR on the next tempfile call
    try:
        yield root
    finally:
        if saved is None:
            os.environ.pop("TMPDIR", None)
        else:
            os.environ["TMPDIR"] = saved
        os.environ["PATH"] = path
        tempfile.tempdir = None
        shutil.rmtree(root, ignore_errors=True)


def check_stop_needs_only_human_answer():
    result = run([sys.executable, str(ROOT / 'bin/one_reply.test.py')])
    check(result.returncode == 0, 'one-reply regression: ' + result.stdout + result.stderr)
    check('answer_verification.take_notes(payload)' in read('bin/prompt_hook.py'), 'the two silent notes lost their next-turn consumer')
    check('scenario_preconditions.record_step(' in read('bin/obligations.py'), 'Stop lost the silent walk-history writer')


if __name__ == "__main__":
    if "--selection-json" not in sys.argv:  # it only reads, and a landing waits for it: 34 s at that priority under load, 3 s without
        run_in_background_priority()
    with isolated_tmpdir():
        sys.exit(main())
