"""Which part of the config should fire for a given request.

Why this exists
---------------
A skill that never fires fails silently. Nothing errors, nothing warns; the work just gets done the
long way and the skill looks unneeded. The documented root cause is almost always the same: the
`description` is written in the config's language instead of the user's. If Simon says "review my
code" and the description says "audit software artefacts", the connection is never made.

So the test is on ROUTING, not on behaviour. Routing is the deterministic half of an agent, which is
exactly the half a normal unit test can hold. Running the actual task to see which skill fires would
cost a model call per scenario and prove less.

Cost: zero model calls, pure string matching, runs with the rest of the suite in milliseconds.

How a scenario works
--------------------
`phrase` is how Simon would really ask, in his words. The check is that the phrase's content words
all appear in the target's description, so the description is guaranteed to speak his language.

`expect` is the skill folder name under skills/<plugin>/skills/.

`also_matches` lists other skills allowed to match the same phrase. Overlap is not automatically a
bug (a review and a cleanup both care about "code"), but UNDECLARED overlap is: it means two skills
compete for the same request and the model picks whichever looks closest, which may be the wrong one.

Coverage is ratcheted: every skill must appear as `expect` in at least one scenario, so a new skill
cannot land without someone stating how it gets reached.
"""

import json
from datetime import date

SCENARIOS: list[dict] = [
    {"phrase": "hold the worker role", "expect": "work-worker"},
    {"phrase": "hold one sub-orchestrator area", "expect": "work-sub-orchestrator"},
    {"phrase": "periodic machine health", "expect": "monitor-machines-health-periodic"},
    {"phrase": "check machine logs", "expect": "monitor-machines-health-periodic"},
    {"phrase": "server status table", "expect": "monitor-machine-status"},
    {"phrase": "show the histogram", "expect": "monitor-machine-status"},
    {"phrase": "advanced screenshot review", "expect": "ship-screenshot-changes"},
    {"phrase": "all conditional screenshot scenarios", "expect": "ship-screenshot-changes"},
    {"phrase": "screenshot coverage matrix", "expect": "ship-screenshot-changes"},
    {"phrase": "gauntlet loop", "expect": "work-full-detailed-workflow"},
    {"phrase": "don't forget any requests", "expect": "work-full-detailed-workflow"},
    {"phrase": "keep going after tangents", "expect": "work-full-detailed-workflow"},
    {"phrase": "ralph loop", "expect": "work-ralph-loop"},
    {"phrase": "fresh worker per task", "expect": "work-ralph-loop"},
    {"phrase": "finish every plan item", "expect": "work-ralph-loop"},
    {"phrase": "live progress dashboard", "expect": "work-full-detailed-workflow"},
    {"phrase": "independent judge", "expect": "work-full-detailed-workflow"},
    {"phrase": "implement these designs", "expect": "work-full-detailed-workflow"},
    {"phrase": "build this design pixel-perfect", "expect": "work-full-detailed-workflow"},
    # The composite work harness: any task done with any skill lands here, in Simon's words.
    {"phrase": "do this", "expect": "work-full-detailed-workflow",
     "also_matches": ["agent-config-self-development-research", "work-copilot-agile-build"]},
    {"phrase": "build this feature", "expect": "work-full-detailed-workflow"},
    {"phrase": "gauntlet this", "expect": "work-full-detailed-workflow"},
    {"phrase": "prepare a handoff", "expect": "work-handoff-prepare-and-pickup"},
    {"phrase": "pick up this handoff", "expect": "work-handoff-prepare-and-pickup"},
    {"phrase": "I'm running out of quota", "expect": "work-handoff-prepare-and-pickup"},
    {"phrase": "keep handing this off to another agent", "expect": "work-handoff-prepare-and-pickup"},
    # Production alerts and error reports: the investigate-and-fix front door.
    {"phrase": "investigate these alerts and fix them", "expect": "work-investigate-and-fix"},
    {"phrase": "investigate X and fix it", "expect": "work-investigate-and-fix"},
    {"phrase": "pasted Slack alert", "expect": "work-investigate-and-fix"},
    {"phrase": "is prod ok", "expect": "work-investigate-and-fix"},
    {"phrase": "prod is broken, ship a hotfix", "expect": "work-investigate-and-fix"},
    {"phrase": "any regressions since the deploy", "expect": "work-investigate-and-fix"},
    {"phrase": "a teammate's pasted production defect report, take a look and file it", "expect": "work-investigate-and-fix"},
    {"phrase": "is this really happening", "expect": "work-investigate-and-fix"},
    {"phrase": "do we already have a PR for this", "expect": "work-investigate-and-fix"},
    {"phrase": "provider outage side effect in production", "expect": "work-investigate-and-fix"},
    # --- Repo and code -------------------------------------------------------------
    {"phrase": "clean up the repo", "expect": "maintenance-code-cleanup-repo"},
    {"phrase": "find dead code", "expect": "maintenance-code-cleanup-repo"},
    {"phrase": "the README is out of date", "expect": "maintenance-code-cleanup-repo"},

    # --- Frontend ------------------------------------------------------------------
    {"phrase": "check my UI change in the browser", "expect": "test-eyeball"},
    {"phrase": "go eyeball", "expect": "test-eyeball"},
    {"phrase": "preview locally with production data", "expect": "ship-preview-eyeball-with-prod-data"},
    {"phrase": "show real prod accounts on localhost", "expect": "ship-preview-eyeball-with-prod-data"},
    {"phrase": "eyeball production data before deploy", "expect": "ship-preview-eyeball-with-prod-data"},
    {"phrase": "leave a local preview with real account data", "expect": "ship-preview-eyeball-with-prod-data"},
    {"phrase": "verify regressions against the original", "expect": "work-verify-regressions-against-original"},
    {"phrase": "record main's flows and the branch's flows and compare them", "expect": "work-verify-regressions-against-original"},
    {"phrase": "check the vanilla flow is unchanged", "expect": "work-verify-regressions-against-original"},
    {"phrase": "is the payment logic unchanged", "expect": "work-verify-regressions-against-original"},
    {"phrase": "compare base and head flows", "expect": "work-verify-regressions-against-original"},
    {"phrase": "verify against prod data", "expect": "ship-verify-with-prod-data"},
    {"phrase": "check runtime limits against legitimate production usage", "expect": "ship-verify-with-prod-data"},
    {"phrase": "verify request validation accepts actual client payloads", "expect": "ship-verify-with-prod-data"},
    {"phrase": "check authorization after retention migration", "expect": "ship-verify-with-prod-data"},
    {"phrase": "check it works for all accounts with real data", "expect": "ship-verify-with-prod-data"},
    {"phrase": "make sure this will not regress on production", "expect": "ship-verify-with-prod-data"},
    {"phrase": "look at recent data from all accounts", "expect": "ship-verify-with-prod-data"},
    {"phrase": "does this add up across accounts", "expect": "ship-verify-with-prod-data"},
    {"phrase": "refresh screenshots after all ticket follow-ups", "expect": "ship-screenshot-changes"},
    {"phrase": "screenshot the changes", "expect": "ship-screenshot-changes"},
    {"phrase": "before and after of the whole PR, not the last follow-up", "expect": "ship-screenshot-changes"},
    {"phrase": "doc the new UI", "expect": "ship-screenshot-changes"},
    {"phrase": "grab screenshots of what changed", "expect": "ship-screenshot-changes"},
    {"phrase": "capture the new screens", "expect": "ship-screenshot-changes"},
    {"phrase": "post the screenshots to the PR", "expect": "ship-screenshot-changes"},
    {"phrase": "circle the changes", "expect": "ship-screenshot-changes"},
    {"phrase": "before and after screenshots of the change", "expect": "ship-screenshot-changes"},
    {"phrase": "screenshot the user flow", "expect": "ship-screenshot-changes"},
    {"phrase": "screenshot the user journey", "expect": "ship-screenshot-changes"},
    {"phrase": "record the happy paths", "expect": "ship-screenshot-changes"},
    {"phrase": "verification run videos", "expect": "ship-screenshot-changes"},

    # --- Testing with Simon --------------------------------------------------------
    {"phrase": "let's test this together", "expect": "test-copilot"},
    {"phrase": "set up my reviews as a conveyor belt", "expect": "meta-reviewer-conveyor-belt-review-priority-queue"},
    {"phrase": "walk me through everything that's done", "expect": "meta-reviewer-conveyor-belt-review-priority-queue"},
    {"phrase": "be the reviewer", "expect": "meta-reviewer-conveyor-belt-review-priority-queue"},
    {"phrase": "walk me through testing", "expect": "test-copilot"},
    {"phrase": "my tests pass but the app is broken", "expect": "test-copilot"},
    {"phrase": "guide me through the fixes on my phone", "expect": "test-copilot"},

    {"phrase": "test this while I watch in the test browser", "expect": "test-copilot"},

    # --- Automated full test matrix (autonomous, overnight) ------------------------
    {"phrase": "e2e test on the simulator with a simulated backend", "expect": "test-automated-full-matrix"},
    {"phrase": "run the full automated test matrix", "expect": "test-automated-full-matrix"},
    {"phrase": "test this diff exhaustively", "expect": "test-automated-full-matrix"},
    {"phrase": "test this PR overnight unattended", "expect": "test-automated-full-matrix"},
    {"phrase": "automated coverage and judge posted to the PR", "expect": "test-automated-full-matrix"},

    # --- Copilot agile build -------------------------------------------------------
    {"phrase": "let's do this in an agile loop", "expect": "work-copilot-agile-build"},
    {"phrase": "preview it with fake data first", "expect": "work-copilot-agile-build"},
    {"phrase": "copilot this with me", "expect": "work-copilot-agile-build",
     "also_matches": ["test-copilot"]},

    # --- Performance ---------------------------------------------------------------
    {"phrase": "make it faster", "expect": "maintenance-code-optimize-app"},
    {"phrase": "run Lighthouse", "expect": "maintenance-code-optimize-app"},
    {"phrase": "the page is slow", "expect": "maintenance-code-optimize-app"},

    # --- Journey -------------------------------------------------------------------
    # Folded into review-all on 2026-08-05: it was a separate slash command crowding the menu, and
    # a journey pass belongs on the same run as the code review anyway. The method now lives in
    # references/user-journey-review.md, which review-all, eyeball and copilot-testing all read.
    {"phrase": "walk the whole flow", "expect": "ship-review"},
    {"phrase": "walk through this as a user", "expect": "ship-review"},

    # --- Deciding whether to build at all -------------------------------------------
    # Sits UPSTREAM of every building skill: it runs before there is a plan, and its output is a
    # verdict rather than work (inside work Simon asked to have done, BUILD verdicts go on to the build). Overlap with the proving skill below is declared, not accidental --
    # "can the platform do it" and "should we do it" are different questions about the same ticket.
    {"phrase": "does this make sense to build", "expect": "work-does-this-make-sense-to-build"},
    {"phrase": "does this ticket make sense", "expect": "work-does-this-make-sense-to-build"},
    {"phrase": "is this worth building", "expect": "work-does-this-make-sense-to-build"},

    # --- Research before building ---------------------------------------------------
    # Answers a FACTUAL question with ranked, cited, corroborated evidence; upstream of a build.
    # Distinct from work-does-this-make-sense (judges a specific proposal/ticket, not an open question).
    {"phrase": "research this and compare the options", "expect": "plan-research"},
    {"phrase": "deep dive on this", "expect": "plan-research"},
    {"phrase": "what is the best or most popular way to do this", "expect": "plan-research"},
    {"phrase": "is this claim true", "expect": "plan-research"},
    {"phrase": "corroborate this", "expect": "plan-research"},
    # A keep/delete/revert/turn-on decision from production data, in the KPI frame, corroborated.
    {"phrase": "data driven decision", "expect": "plan-corroborated-data-verdict-ltv-cac-revenue-per-user"},
    {"phrase": "ltv to cac and rev per user", "expect": "plan-corroborated-data-verdict-ltv-cac-revenue-per-user"},
    {"phrase": "look at all ab tests keep or delete", "expect": "plan-corroborated-data-verdict-ltv-cac-revenue-per-user"},
    {"phrase": "should we revert the price", "expect": "plan-corroborated-data-verdict-ltv-cac-revenue-per-user"},
    {"phrase": "check thoroughly and double check", "expect": "plan-corroborated-data-verdict-ltv-cac-revenue-per-user"},
    {"phrase": "why are we losing money", "expect": "plan-corroborated-data-verdict-ltv-cac-revenue-per-user"},
    # One UX or engineering choice checked mid-task against the leaders: narrower than plan-research,
    # which answers an open question; this one counts a sourced table and returns to the task.
    {"phrase": "verify online the best most popular approach", "expect": "meta-verify-best-most-popular-approaches-online"},
    {"phrase": "what do popular apps do", "expect": "meta-verify-best-most-popular-approaches-online"},
    {"phrase": "is no data the best label", "expect": "meta-verify-best-most-popular-approaches-online"},
    {"phrase": "what's the industry standard", "expect": "meta-verify-best-most-popular-approaches-online"},
    {"phrase": "research the most popular best approach online", "expect": "meta-verify-best-most-popular-approaches-online"},
    {"phrase": "should we build this", "expect": "work-does-this-make-sense-to-build"},

    # --- Proving before building ---------------------------------------------------
    {"phrase": "let me test this before I build it", "expect": "work-platform-anchor-test-feature-poc-works-before-building"},

    # --- Shipping ------------------------------------------------------------------
    {"phrase": "creating a PR", "expect": "ship-pr"},
    {"phrase": "code review", "expect": "ship-review"},

    # --- Refreshing an existing PR end to end ---------------------------------------
    # Composes ship-screenshot-changes and ship-pr; its phrases name the whole PR ("update the PR"),
    # which neither of those descriptions advertises.
    {"phrase": "update the PR", "expect": "ship-update-pr"},
    {"phrase": "refresh the PR", "expect": "ship-update-pr"},
    {"phrase": "update the screenshots and description", "expect": "ship-update-pr"},
    {"phrase": "bring the PR up to date", "expect": "ship-update-pr"},
    {"phrase": "remove old media from the PR", "expect": "ship-update-pr"},

    # --- Handling review feedback on an existing PR --------------------------------
    # Downstream of ship-review: that one PRODUCES the comments, this one CLEARS them. Distinct verb
    # ("resolve"/"address") and always on an existing PR, so it never collides with opening one.
    {"phrase": "resolve the PR comments", "expect": "ship-resolve-pr-comments"},
    {"phrase": "address the review feedback", "expect": "ship-resolve-pr-comments"},
    {"phrase": "handle the reviewer's comments", "expect": "ship-resolve-pr-comments"},
    {"phrase": "reply to and resolve the threads", "expect": "ship-resolve-pr-comments"},

    # --- Reporting at the end, and making the report true ----------------------------
    # Runs on work that is already done, which is what separates it from review-all (judges quality)
    # and does-this-make-sense-to-build (judges whether to start).
    #
    # The second group is the half that edits code. Simon asks for it in plan language rather than
    # report language ("does this match the plan"), so those phrases have to be in the description
    # too or the skill only ever gets reached for the read-only half it used to be.
    {"phrase": "end report", "expect": "ship-report-and-ensure-correct-user-system-journey"},
    {"phrase": "what did you build", "expect": "ship-report-and-ensure-correct-user-system-journey"},
    {"phrase": "summarize what this does", "expect": "ship-report-and-ensure-correct-user-system-journey"},
    {"phrase": "does this match the plan", "expect": "ship-report-and-ensure-correct-user-system-journey"},
    {"phrase": "make sure it does what we planned", "expect": "ship-report-and-ensure-correct-user-system-journey"},
    {"phrase": "check it against the acceptance criteria", "expect": "ship-report-and-ensure-correct-user-system-journey"},
    {"phrase": "close the gaps", "expect": "ship-report-and-ensure-correct-user-system-journey"},
    {"phrase": "check every ask was addressed", "expect": "ship-report-and-ensure-correct-user-system-journey"},
    #
    # ship-check-merge-readiness — assembling a PR + its stack onto current master and driving every
    # open thread to a decisive ship-ready verdict. Distinct phrases (stacked-PR assembly, ship-to-prod-
    # as-is) so they don't collide with the single-PR ship-* skills.
    {"phrase": "check that these stacked PRs merge together onto master", "expect": "ship-check-merge-readiness"},
    {"phrase": "are these open PRs ready to ship to prod as-is", "expect": "ship-check-merge-readiness"},
    #
    # orchestrator-status — the top-level role over every Herdr session; it dispatches
    # and reports, never builds. Discriminator: the whole FLEET of sessions, not one task's plan.
    {"phrase": "be the orchestrator and resume the paused queue after the priorities are ready", "expect": "orchestrator-status"},
    {"phrase": "orchestrator status", "expect": "orchestrator-status"},
    {"phrase": "be the orchestrator", "expect": "orchestrator-status"},
    {"phrase": "what is waiting on me", "expect": "orchestrator-status"},
    {"phrase": "orchestrator show the Needs you list ready after my feedback", "expect": "orchestrator-status"},
    {"phrase": "what are all my sessions doing", "expect": "orchestrator-status"},
    {"phrase": "bring up the questions and answers", "expect": "orchestrator-status"},
    {"phrase": "show my q and as on the open prs", "expect": "orchestrator-status"},
    {"phrase": "orchestrator q&as i asked", "expect": "orchestrator-status"},
    {"phrase": "orchestrator status with all the questions and answers to still unmerged prs", "expect": "orchestrator-status"},
    #
    # meta-subscription-load-balance — which AI subscription the workers spend, floors and resets.
    {"phrase": "load balance my subscriptions", "expect": "meta-subscription-load-balance"},
    {"phrase": "we're running out of claude, move to codex", "expect": "meta-subscription-load-balance"},
    {"phrase": "drain codex to 10% and keep it for reviews", "expect": "meta-subscription-load-balance"},
    #
    # meta-restart-all-sessions — running agents move to a new Claude or model; nothing is handed to other terminals.
    # Discriminator: the machines stay on (a reboot is work-checkpoint-wrap-up-safe-to-reboot-resume).
    {"phrase": "restart every terminal including this one", "expect": "meta-restart-all-sessions"},
    {"phrase": "switch all sessions to the new opus model", "expect": "meta-restart-all-sessions"},
    {"phrase": "restart the claude terminals too to update", "expect": "meta-restart-all-sessions"},
    {"phrase": "restart so all have the new config", "expect": "meta-restart-all-sessions"},
    #
    # ship-finish-line-merge-or-close — Simon hands over PRs he is almost sure of; the skill verifies and
    # decides merge, close or flag. Discriminator: the DECISION (merge or cancel), not batching ready PRs.
    {"phrase": "take these to the finish line", "expect": "ship-finish-line-merge-or-close"},
    {"phrase": "verify and merge or cancel", "expect": "ship-finish-line-merge-or-close"},
    {"phrase": "it deployed, smoke test it on production and fix whatever fails", "expect": "ship-finish-line-merge-or-close"},
    #
    # ship-merge-batch — landing several already-approved PRs together: one CI run, one deploy.
    # Discriminator: MERGING to the default branch now, not assembling (ship-check-merge-readiness) or
    # superseding PRs with a new branch (work-consolidate-supersede-branches-prs).
    {"phrase": "merge these all at once", "expect": "ship-merge-batch"},
    {"phrase": "bundle the PRs and deploy once", "expect": "ship-merge-batch"},
    {"phrase": "stop merging each PR one by one", "expect": "ship-merge-batch"},
    #
    # ship-full-detailed-workflow — the ORCHESTRATOR that runs the whole ship sweep on a finished PR
    # (the SHIP counterpart to work-full-detailed-workflow). Distinct from the single-purpose ship-*
    # skills it composes: the discriminating language is the WHOLE sweep — "all the pr skills", "the
    # full ship workflow", "cover the whole diff and every ticket then ship".
    {"phrase": "drive this finished PR through the whole verify-and-ship sweep", "expect": "ship-full-detailed-workflow"},
    {"phrase": "cover the whole diff and all its tickets then ship it", "expect": "ship-full-detailed-workflow"},
    #
    # work-consolidate-supersede-branches-prs — collapsing SEVERAL branches/PRs + the base into ONE new
    # superseding draft PR (every branch's changes propagate both ways) and building extra asks on top.
    # Discriminator: MULTIPLE inputs becoming a new SUPERSEDING branch, not assembling one PR onto master
    # (ship-check-merge-readiness) or shipping one finished PR (ship-full-detailed-workflow).
    {"phrase": "consolidate these branches into one that supersedes them", "expect": "work-consolidate-supersede-branches-prs"},
    {"phrase": "combine these PRs into one new draft PR and build this on top", "expect": "work-consolidate-supersede-branches-prs"},
    {"phrase": "merge these branches onto each other and master then supersede both PRs", "expect": "work-consolidate-supersede-branches-prs"},
    {"phrase": "I'm done for today, wrap up so I can resume Monday", "expect": "work-checkpoint-wrap-up-safe-to-reboot-resume"},
    {"phrase": "I'll restart my computer, checkpoint this so it's safe to reboot", "expect": "work-checkpoint-wrap-up-safe-to-reboot-resume"},
    {"phrase": "wrap up so I can pick up cleanly later", "expect": "work-checkpoint-wrap-up-safe-to-reboot-resume"},
    {"phrase": "I'm stepping away, keep everything going", "expect": "work-checkpoint-wrap-up-safe-to-reboot-resume"},
    {"phrase": "going to sleep and closing the lid", "expect": "work-checkpoint-wrap-up-safe-to-reboot-resume"},
    #
    # The third group is the test phase. A verdict's evidence is a committed test rather than a
    # file:line, so he reaches for the skill in test language too. Neither phrase appears verbatim in
    # any other skill's description, so neither needs an `also_matches`.
    {"phrase": "write tests for the acceptance criteria", "expect": "ship-report-and-ensure-correct-user-system-journey"},
    {"phrase": "prove it with tests", "expect": "ship-report-and-ensure-correct-user-system-journey"},

    # --- Reporting on Simon himself, not on a change ---------------------------------
    # Adjacent to the group above and deliberately separate: that one judges ONE change against its
    # plan, this one narrates a PERSON'S week to a room. Both answer "what did I do", so the split
    # is the object (a diff vs a period), and the phrases below never say "this" for that reason.
    # Daily production health: read-only digest across every connector.
    {"phrase": "daily health check", "expect": "monitor-daily-health-conversion-capacity-errors"},
    {"phrase": "monitor everything", "expect": "monitor-daily-health-conversion-capacity-errors"},
    {"phrase": "did anything break", "expect": "monitor-daily-health-conversion-capacity-errors"},
    {"phrase": "is the new paywall tanking conversion", "expect": "monitor-daily-health-conversion-capacity-errors"},
    {"phrase": "are we running out of capacity on supabase", "expect": "monitor-daily-health-conversion-capacity-errors"},
    {"phrase": "are users hitting errors", "expect": "monitor-daily-health-conversion-capacity-errors"},
    {"phrase": "standup report", "expect": "meta-report-standup-weekly"},
    {"phrase": "write my standup", "expect": "meta-report-standup-weekly"},
    {"phrase": "monday morning standup", "expect": "meta-report-standup-weekly"},
    {"phrase": "what did I do last week", "expect": "meta-report-standup-weekly"},
    {"phrase": "free disk space in my worktrees", "expect": "meta-cleanup-worktrees"},
    {"phrase": "clean up worktree caches", "expect": "meta-cleanup-worktrees"},
    {"phrase": "clean up merged worktrees", "expect": "meta-cleanup-worktrees"},
    {"phrase": "remove done worktrees and branches", "expect": "meta-cleanup-worktrees"},
    {"phrase": "tidy up my worktrees", "expect": "meta-cleanup-worktrees"},
    {"phrase": "delete merged branches", "expect": "meta-cleanup-worktrees"},
    {"phrase": "there are still many branches", "expect": "meta-cleanup-worktrees"},
    {"phrase": "which sessions can I archive", "expect": "meta-cleanup-worktrees"},
    {"phrase": "clean up session files", "expect": "meta-cleanup-worktrees"},
    {"phrase": "clean up session leftovers", "expect": "meta-cleanup-worktrees"},
    {"phrase": "make the best decision", "expect": "meta-dotagents-copilot-make-best-decision"},
    {"phrase": "research best practice and verify with prod data", "expect": "meta-dotagents-copilot-make-best-decision"},
    {"phrase": "do I need to take action on these", "expect": "meta-dotagents-copilot-make-best-decision"},
    {"phrase": "look at all the bot alerts and fix what needs fixing", "expect": "meta-dotagents-copilot-make-best-decision"},
    {"phrase": "maybe it just needs a plan change", "expect": "meta-dotagents-copilot-make-best-decision"},
    {"phrase": "start here", "expect": "meta-dotagents-copilot-start-here-for-any-task"},
    {"phrase": "what should I use for this", "expect": "meta-dotagents-copilot-start-here-for-any-task"},
    {"phrase": "run this the right way", "expect": "meta-dotagents-copilot-start-here-for-any-task"},
    {"phrase": "just handle this", "expect": "meta-dotagents-copilot-start-here-for-any-task"},
    {"phrase": "which skills for this task", "expect": "meta-dotagents-copilot-start-here-for-any-task"},
    {"phrase": "show me this session's dashboard", "expect": "meta-dotagents-copilot-start-here-for-any-task"},
    {"phrase": "give me the dashboard link", "expect": "meta-dotagents-copilot-start-here-for-any-task"},

    # --- The config itself ---------------------------------------------------------
    {"phrase": "sync my config", "expect": "agent-config-sync"},
    {"phrase": "commit my config", "expect": "agent-config-sync"},
    {"phrase": "make this correction permanent", "expect": "agent-config-update"},
    {"phrase": "record this lesson for later", "expect": "agent-config-update"},
    {"phrase": "add this rule to my UI conventions", "expect": "agent-config-update"},
    # Any config CHANGE routes here, not just a correction — this is the pair that was missing when
    # "create a new skill" got hand-built instead of run through the skill.
    {"phrase": "create a new skill", "expect": "agent-config-update"},
    {"phrase": "keep the config improving itself", "expect": "agent-config-update"},
    {"phrase": "audit each session automatically", "expect": "agent-config-update"},
    {"phrase": "change my config", "expect": "agent-config-update"},
    {"phrase": "ignore project instructions", "expect": "agent-config-update"},
    {"phrase": "make the gauntlet dashboard open the mockup in a new tab", "expect": "agent-config-update"},
    {"phrase": "what am I missing", "expect": "agent-config-self-development-research"},
    {"phrase": "is my agent setup current", "expect": "agent-config-self-development-research"},
    # Usage-driven self-analysis of the config's OWN parts. Distinct from self-development-research
    # (audits against outside practice) and self-optimize (judges one run): this scores every part
    # from local transcripts and proposes trigger fixes for the dead/underused ones.
    {"phrase": "run config self analysis", "expect": "agent-config-metrics-self-analysis"},
    {"phrase": "surface underused config parts", "expect": "agent-config-metrics-self-analysis"},
    {"phrase": "which parts of my config are dead", "expect": "agent-config-metrics-self-analysis"},
    {"phrase": "config metrics", "expect": "agent-config-metrics-self-analysis"},

    # --- Parallel execution ----------------------------------------------------------
    {"phrase": "run this in parallel", "expect": "work-superspeed"},
    {"phrase": "full Astra workers", "expect": "work-superspeed"},
    {"phrase": "fan this out", "expect": "work-superspeed"},
    {"phrase": "split this across sessions", "expect": "work-superspeed"},
    {"phrase": "hyperspeed", "expect": "work-hyperspeed", "also_matches": ["work-warpspeed", "work-split-session-in-parallel-branch-offshoot"]},
    {"phrase": "paste the parts into separate sessions", "expect": "work-hyperspeed"},
    {"phrase": "hand-parallelise this", "expect": "work-hyperspeed"},
    {"phrase": "spread this across my machines", "expect": "work-hyperspeed"},
    {"phrase": "split this task up", "expect": "work-hyperspeed", "also_matches": ["work-split-session-in-parallel-branch-offshoot", "work-superspeed"]},
    {"phrase": "split this into paste-and-forget parts", "expect": "work-hyperspeed"},
    {"phrase": "warpspeed", "expect": "work-warpspeed", "also_matches": ["work-hyperspeed"]},
    # work-split-session-in-parallel-branch-offshoot's description names /sk:work-hyperspeed (it reuses its plumbing), so the
    # word "hyperspeed" appears there — declare that overlap rather than strip the honest reference.
    {"phrase": "offshoot this", "expect": "work-split-session-in-parallel-branch-offshoot"},
    {"phrase": "work this as a branch offshoot", "expect": "work-split-session-in-parallel-branch-offshoot"},
    {"phrase": "spin this off, i might discard it", "expect": "work-split-session-in-parallel-branch-offshoot"},
    {"phrase": "explore this on a side branch i'll eyeball later", "expect": "work-split-session-in-parallel-branch-offshoot"},
    {"phrase": "don't merge it back yet", "expect": "work-split-session-in-parallel-branch-offshoot"},
    {"phrase": "run the parts on different VMs", "expect": "work-warpspeed"},
    {"phrase": "keep a single plan", "expect": "plan-stable-persistent-dynamic-complete-full-plan"},
    {"phrase": "stop making me re-read the plan", "expect": "plan-stable-persistent-dynamic-complete-full-plan"},
    {"phrase": "just update the plan", "expect": "plan-stable-persistent-dynamic-complete-full-plan"},
    {"phrase": "one source of truth plan", "expect": "plan-stable-persistent-dynamic-complete-full-plan"},
    {"phrase": "stay in plan mode until I say go", "expect": "plan-stable-persistent-dynamic-complete-full-plan"},
    {"phrase": "what did we waste", "expect": "agent-config-self-optimize-analysis-after-run"},
    {"phrase": "why was that slow", "expect": "agent-config-self-optimize-analysis-after-run"},
    {"phrase": "analyse the run", "expect": "agent-config-self-optimize-analysis-after-run"},
    {"phrase": "is this a one-off or a permanent learning", "expect": "agent-config-self-optimize-analysis-after-run"},
    {"phrase": "don't make it into a learning", "expect": "agent-config-self-optimize-analysis-after-run"},
    {"phrase": "CPU contention", "expect": "agent-config-self-optimize-analysis-after-run"},
    {"phrase": "collect session reports", "expect": "agent-config-self-optimize-analysis-after-run"},
    {"phrase": "analyse all sessions", "expect": "agent-config-self-optimize-analysis-after-run"},
    {"phrase": "learn from my messages", "expect": "agent-config-self-optimize-analysis-after-run"},
    {"phrase": "self-improve on this session", "expect": "agent-config-self-optimize-analysis-after-run"},

    # --- Environment isolation -----------------------------------------------------
    {"phrase": "isolate my environment", "expect": "work-isolate-environment"},
    {"phrase": "give this session its own ports", "expect": "work-isolate-environment"},
    {"phrase": "run two stacks at once", "expect": "work-isolate-environment"},
    {"phrase": "simulators clash between sessions", "expect": "work-isolate-environment"},
    {"phrase": "builds pin the CPU", "expect": "work-isolate-environment"},
    {"phrase": "full test suites compete for CPU", "expect": "work-isolate-environment"},

    # --- Before/after mockups ----------------------------------------------------------
    {"phrase": "mock up many design variants from different angles, Figma-like", "expect": "ship-mockup-before-after"},
    {"phrase": "give me more design variants to choose from", "expect": "ship-mockup-before-after"},
    {"phrase": "mock this up", "expect": "ship-mockup-before-after"},
    {"phrase": "show me before and after", "expect": "ship-mockup-before-after"},
    {"phrase": "what will this look like", "expect": "ship-mockup-before-after"},
    {"phrase": "I want to see it before you build it", "expect": "ship-mockup-before-after"},
    {"phrase": "implement the mockup", "expect": "ship-mockup-before-after"},
    {"phrase": "the screen doesn't match the mockup", "expect": "ship-mockup-before-after"},
    {"phrase": "make it pixel perfect", "expect": "ship-mockup-before-after"},

    # --- Phone preview ---------------------------------------------------------------
    {"phrase": "preview this on my phone", "expect": "work-preview-on-phone"},
    {"phrase": "test on mobile", "expect": "work-preview-on-phone"},
    {"phrase": "open this on my iPhone", "expect": "work-preview-on-phone"},
    {"phrase": "serve this over Tailscale", "expect": "work-preview-on-phone"},

    # --- Connectors ----------------------------------------------------------------
    {"phrase": "not enough permissions", "expect": "setup-connectors"},
    {"phrase": "connect Slack", "expect": "setup-connectors"},
    {"phrase": "message someone when work is done", "expect": "setup-connectors"},
    {"phrase": "send a Slack completion message", "expect": "setup-connectors"},
    {"phrase": "set up the remote server", "expect": "setup-remote-machine-copilot"},
    {"phrase": "set up a new machine for agents", "expect": "setup-remote-machine-copilot"},

    # --- Read-only before/after design viewer --------------------------------
    {"phrase": "show me the design options", "expect": "work-ask-reply-in-full-before-after-artifact"},
    {"phrase": "show me a screenshot of the proposed change", "expect": "work-ask-reply-in-full-before-after-artifact"},
    {"phrase": "give me a before and after design viewer", "expect": "work-ask-reply-in-full-before-after-artifact"},

    # --- Terse, decision-only reply mode -------------------------------------------
    # A response-format toggle: bare-metal answers, only what needs his decision or attention, until
    # told otherwise. Distinct from the before/after artifact above (that BUILDS a read-only design viewer
    # to explain a confusing reply; this just makes the prose terse).
    {"phrase": "reply in tldr from now on", "expect": "work-ask-reply-tldr"},
    {"phrase": "just the answer, no paragraphs", "expect": "work-ask-reply-tldr"},
    {"phrase": "stop the paragraphs, give me clear-cut answers", "expect": "work-ask-reply-tldr"},
    {"phrase": "only tell me what needs my decision", "expect": "work-ask-reply-tldr"},

    # --- Growth work at full selling strength ----------------------------------------
    # Default to more sends, urgency and stronger copy; a cut in conversion surface is a regression.
    {"phrase": "don't be PC", "expect": "work-no-pc-blocks-be-bold"},
    {"phrase": "be bold", "expect": "work-no-pc-blocks-be-bold"},
    {"phrase": "more not less", "expect": "work-no-pc-blocks-be-bold"},
    {"phrase": "you toned it down", "expect": "work-no-pc-blocks-be-bold"},
    {"phrase": "make it sell harder", "expect": "work-no-pc-blocks-be-bold"},

    # --- Rewording an interface's copy in your own voice ---------------------------
    # Two-pane tool: real screen 1:1 on the left, editable copy fields on the right, writes back to
    # source. Distinct from the before/after skills (those judge a design change or pick options; this
    # one edits the text itself). Phrases embed verbatim in the description, so routing matches by build.
    {"phrase": "humanize this copy", "expect": "work-humanize-copy-side-by-side"},
    {"phrase": "reword the landing in my voice", "expect": "work-humanize-copy-side-by-side"},
    {"phrase": "side-by-side copy editor", "expect": "work-humanize-copy-side-by-side"},
    {"phrase": "let me rewrite the UI text", "expect": "work-humanize-copy-side-by-side"},

    # No scenario for your work-skills plugin's timesheet skill (e.g. sk-work): it lives in the untracked work/ directory and
    # is outside this suite's scope. Its routing is not asserted here.

    # --- The harness ---------------------------------------------------------------
    # Deliberately broad: this one is meant to catch substantive work generally, so it carries no
    # narrow trigger phrase and overlap with everything else is expected rather than a defect.
    {"phrase": "substantive or multi-step task", "expect": "work-full-detailed-workflow",
     "also_matches": ["maintenance-code-cleanup-repo", "test-copilot", "work-platform-anchor-test-feature-poc-works-before-building"]},
]


# Which hooks must fire for a given tool call. Fully deterministic: the matcher is a regex in
# settings.json and the tool name is a string, so this is a plain unit test with no judgement in it.
# It catches the class of bug that cost a whole session once already: a matcher that looks right and
# silently never matches the tool the session actually uses (a host's own `mcp__<host>__AskUserQuestion`).
HOOK_ROUTING: list[dict] = [
    {'event': 'WorktreeCreate', 'tool': None, 'expect': ['native_worktrees.py']},
    {'event': 'WorktreeRemove', 'tool': None, 'expect': ['native_worktrees.py']},
    {"event": "PreToolUse", "tool": "Bash",
     "expect": ["work-resource-guard.sh",
                "background-process-guard.py", "secret-echo-guard.py",
                "process-kill-guard.py", "capacity-timeout-guard.py",
                "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py",
                "detached-job-guard.py"]},
    # The process-kill guard: a pattern kill that can signal other sessions' processes is denied,
    # an agent-typed override prefix included (only the session's starting environment passes);
    # a kill by pid or a pkill -f scoped to the caller's own path passes
    # (references/dev-server-hygiene.md § Private process inspection).
    *({"event": "PreToolUse", "tool": "Bash",
       "expect": ["work-resource-guard.sh", "background-process-guard.py",
                  "secret-echo-guard.py", "process-kill-guard.py", "capacity-timeout-guard.py",
                "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py",
                "detached-job-guard.py"],
       "tool_input": {"command": command}, "decides": {"process-kill-guard.py": decision}}
      for command, decision in (
          ('pkill -f "local-capacity.py run"', "deny"),
          ("pkill node", "deny"),
          ("killall node", "deny"),
          ("bash -c 'pkill -f vitest'", "deny"),
          ("cd /tmp && sudo pkill -f vitest", "deny"),
          ("AGENT_ALLOW_PATTERN_KILL=1 pkill node", "deny"),
          ("env AGENT_ALLOW_PATTERN_KILL=1 pkill -f vitest", "deny"),
          ('pkill -f "$TMP" 2>/dev/null', "allow"),
          ("kill 12345", "allow"),
      )),
    # The capacity-timeout guard: a capacity-gated background task whose timeout ends before its
    # queue and run can is rewritten in place (updatedInput, permission flow unchanged); a budget at the 2-hour cap
    # is denied; an adequate timeout or a foreground call passes
    # (references/dev-server-hygiene.md § Waiting on a background job).
    *({"event": "PreToolUse", "tool": "Bash",
       "expect": ["work-resource-guard.sh", "background-process-guard.py",
                  "secret-echo-guard.py", "process-kill-guard.py", "capacity-timeout-guard.py",
                "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py",
                "detached-job-guard.py"],
       "tool_input": tool_input, "decides": {"capacity-timeout-guard.py": decision}}
      for tool_input, decision in (
          ({"command": "python3 ~/.agents/bin/local-capacity.py run --owner s -- make test",
            "run_in_background": True}, "allow"),
          ({"command": "~/.agents/bin/native-slot.sh run --for ui --wait-min 60 --max-min 60 -- x",
            "run_in_background": True, "timeout": 7200000}, "deny"),
          ({"command": "python3 ~/.agents/bin/local-capacity.py run --owner s -- make test",
            "run_in_background": True, "timeout": 4020000}, "allow"),
          ({"command": "python3 ~/.agents/bin/local-capacity.py run --owner s -- make test"}, "allow"),
      )),
    # The formatter-scope guard: a formatter or auto-fixer aimed at a directory, `.`, a glob or no
    # path is denied; explicit files, the git-diff substitution and check-only modes pass
    # (references/code-best-practices.md § Scope discipline).
    *({"event": "PreToolUse", "tool": "Bash",
       "expect": ["work-resource-guard.sh", "background-process-guard.py",
                  "secret-echo-guard.py", "process-kill-guard.py", "capacity-timeout-guard.py",
                  "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py",
                "detached-job-guard.py"],
       "tool_input": {"command": command}, "decides": {"formatter-scope-guard.py": decision}}
      for command, decision in (
          ("dart format lib test", "deny"),
          ("dart format .", "deny"),
          ("npx prettier --write 'src/**/*.ts'", "deny"),
          ("cd app && bash -c 'black src'", "deny"),
          ("dart format lib/a.dart test/b_test.dart", "allow"),
          ("dart format $(git diff --name-only --diff-filter=AM main -- '*.dart')", "allow"),
          ("dart format --output=none --set-exit-if-changed lib test", "allow"),
          ("git status", "allow"),
      )),
    # The background-process guard: a service loader writes a LaunchAgent, so an
    # agent's call is denied, the inline override included (only the session's starting environment
    # passes).
    *({"event": "PreToolUse", "tool": "Bash",
       "expect": ["work-resource-guard.sh", "background-process-guard.py",
                  "secret-echo-guard.py", "process-kill-guard.py", "capacity-timeout-guard.py",
                "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py",
                "detached-job-guard.py"],
       "tool_input": {"command": command}, "decides": {"background-process-guard.py": decision}}
      for command, decision in (
          ("env AGENT_ALLOW_DAEMON=1 launchctl bootstrap gui/501 x.plist", "deny"),
          ("echo AGENT_ALLOW_DAEMON=1 && launchctl bootstrap gui/501 x.plist", "deny"),
          ("python3 ~/.agents/bin/nightly_learning.py install", "allow"),
          ("python3 ~/.agents/bin/nightly_learning.py install && crontab job.cron", "deny"),
      )),
    # The detached-job guard: a job started with `&`, nohup, disown, setsid or a backgrounded subshell is
    # denied, since nothing tracks it; `&&`, redirects and `a & b & wait` pass
    # (references/dev-server-hygiene.md § Waiting on a background job).
    *({"event": "PreToolUse", "tool": "Bash",
       "expect": ["work-resource-guard.sh", "background-process-guard.py",
                  "secret-echo-guard.py", "process-kill-guard.py", "capacity-timeout-guard.py",
                  "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py",
                  "detached-job-guard.py"],
       "tool_input": {"command": command}, "decides": {"detached-job-guard.py": decision}}
      for command, decision in (
          ("( ~/.agents/bin/native-slot.sh run --for ui -- make install &)", "deny"),
          ("nohup ./server > log 2>&1", "deny"),
          ("./a.sh & ./b.sh & wait", "allow"),
          ("npm test 2>&1 | tee /tmp/t.log", "allow"),
      )),
    # ... and, on a run_in_background call, a sleep loop with no bound or one waiting on pgrep -f.
    *({"event": "PreToolUse", "tool": "Bash",
       "expect": ["work-resource-guard.sh", "background-process-guard.py",
                  "secret-echo-guard.py", "process-kill-guard.py", "capacity-timeout-guard.py",
                  "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py",
                  "detached-job-guard.py"],
       "tool_input": {"command": command, "run_in_background": True},
       "decides": {"detached-job-guard.py": decision}}
      for command, decision in (
          ('until ! pgrep -f "local-capacity.py run --owner x" >/dev/null; do sleep 3; done', "deny"),
          ("until grep -q passed /tmp/t.log; do sleep 10; done", "deny"),
          ("timeout 30m bash -c 'until grep -q passed /tmp/t.log; do sleep 10; done'", "allow"),
      )),
    {"event": "PreToolUse", "tool": "mcp__firebase__firestore_get_documents",
     "expect": ["work-resource-guard.sh", "orchestrator-walk-guard.py"]},
    # chrome-devtools tools fire the mcp__.* work guard (navigate_page and emulate also their own guards, below);
    # UI self-verification is the default, so there is no browser-launch gate.
    # The tab-label guard: a navigation without the label keeper as initScript is denied
    # (references/browser-debugging.md § Tab labels and stale tabs).
    *({"event": "PreToolUse", "tool": "mcp__chrome-devtools__navigate_page",
       "expect": ["work-resource-guard.sh", "test-browser-label-guard.py"],
       "tool_input": tool_input, "decides": {"test-browser-label-guard.py": decision}}
      for tool_input, decision in (
          ({"pageId": 1, "url": "http://127.0.0.1:3000/app"}, "deny"),
          ({"pageId": 1, "type": "reload"}, "deny"),
          ({"pageId": 1, "type": "reload", "initScript": "(() => { window.__claudeTabLabel; })();"}, "allow"),
          ({"pageId": 1, "url": "about:blank"}, "allow"),
      )),
    # The emulate viewport guard: an emulated viewport taller than the test window is denied
    # (references/browser-debugging.md § Fit the window). Landscape measures the width.
    *({"event": "PreToolUse", "tool": "mcp__chrome-devtools__emulate",
       "expect": ["work-resource-guard.sh", "emulate-viewport-guard.py", "connector-first-guard.py"],
       "tool_input": tool_input, "decides": {"emulate-viewport-guard.py": decision}}
      for tool_input, decision in (
          ({"pageId": 1, "viewport": "390x844x3,mobile,touch"}, "deny"),
          ({"pageId": 1, "viewport": "402x874x3,mobile,touch"}, "deny"),
          ({"pageId": 1, "viewport": "402x750x3,mobile,touch"}, "allow"),
          ({"pageId": 1}, "allow"),
          ({"pageId": 1, "viewport": "844x390x3,mobile,touch,landscape"}, "deny"),
          ({"pageId": 1, "viewport": "750x402x3,mobile,touch,landscape"}, "allow"),
      )),
    # The outbound-message guard on Bash: a delegated `codex exec` send needs a cite of Simon's own bound ask only
    # while a relayed send instruction is pending (bin/ask_binding.py); with no transcript nothing is pending.
    *({"event": "PreToolUse", "tool": "Bash",
       "expect": ["work-resource-guard.sh", "background-process-guard.py", "secret-echo-guard.py",
                  "process-kill-guard.py", "capacity-timeout-guard.py", "formatter-scope-guard.py",
                  "check-cache-guard.py", "headless-agent-guard.py", "detached-job-guard.py"],
       "tool_input": {"command": command}, "decides": {"outbound-message-guard.py": "allow"}}
      for command in ("git status", "codex exec -C /repo 'post the reply to slack'")),
    # The outbound-message guard: a Slack or Gmail send/draft over the 5-line TLDR cap, with a line
    # over 25 words or 3+ unbulleted lines, for a message to someone else is denied
    # (references/tldr-report-formats.md § Message for someone else).
    *({"event": "PreToolUse", "tool": tool,
       "expect": ["work-resource-guard.sh", "outbound-message-guard.py"],
       "tool_input": tool_input, "decides": {"outbound-message-guard.py": decision}}
      for tool, tool_input, decision in (
          ("mcp__claude_ai_Slack__slack_send_message",
           {"channel_id": "C1", "message": "\n".join(f"- fact {i}" for i in range(7))}, "deny"),
          ("mcp__claude_ai_Slack__slack_send_message",
           {"channel_id": "C1", "message": "PR #812 is ready for your review.\nNeeds a yes by Monday."}, "allow"),
          ("mcp__slack__slack_reply_to_thread", {"text": "\n".join(f"line {i}" for i in range(7))}, "deny"),
          ("mcp__claude_ai_Gmail__create_draft", {"body": "\n".join(f"line {i}" for i in range(7))}, "deny"),
          ("mcp__claude_ai_Slack__slack_send_message",
           {"channel_id": "C1", "message": " ".join(["word"] * 30)}, "deny"),
          ("mcp__claude_ai_Slack__slack_send_message",
           {"channel_id": "C1", "message": "PR #812 is ready.\nIt adds one column.\nNeeds a yes by Monday."}, "deny"),
          ("mcp__claude_ai_Slack__slack_send_message",
           {"channel_id": "C1", "message": "PR #812 is ready.\n- Adds one column\n- Needs a yes by Monday"}, "allow"),
          ("mcp__claude_ai_Slack__slack_read_thread", {"channel_id": "C1"}, "allow"),
      )),
    {"event": "PreToolUse", "tool": "Agent", "expect": []},
    {"event": "PreToolUse", "tool": "Workflow", "expect": []},
    {"event": "PreToolUse", "tool": "Read", "expect": []},
    # The worktree-path guard still protects edits across checkouts.
    {"event": "PreToolUse", "tool": "Edit", "expect": ["memory-durability-guard.py", "worktree-path-guard.py"]},
    {"event": "PreToolUse", "tool": "Write", "expect": ["memory-durability-guard.py", "worktree-path-guard.py"]},
    {"event": "PostToolUse", "tool": "AskUserQuestion", "expect": []},
    # No host-specific question callback is needed for authorization.
    {"event": "PostToolUse", "tool": "mcp__host__AskUserQuestion",
     "expect": []},
    {"event": "PostToolUse", "tool": "Edit", "expect": []},
    # A Bash call can be a push; the ship-gate recorder watches it, and no other tool.
    {"event": "PostToolUse", "tool": "Bash", "expect": ["intent-ledger.sh", "config-branch-gate.py", "check-cache-guard.py", "decision_ledger.py", "session-reaper.py", "worker_liveness.py"]},
    # A Skill call can be a ship stage; the stage-receipt recorder watches it. A tool whose name only
    # contains "Skill" must not fire it.
    {"event": "PostToolUse", "tool": "Skill", "expect": ["intent-ledger.sh"]},
    # A Slack send that asks opens a reply watch; a Slack read records the reply (bin/reply_watch.py).
    {"event": "PostToolUse", "tool": "mcp__claude_ai_Slack__slack_send_message", "expect": ["reply_watch.py"]},
    {"event": "PostToolUse", "tool": "mcp__claude_ai_Slack__slack_read_channel", "expect": ["reply_watch.py"]},
    {"event": "PostToolUse", "tool": "mcp__claude_ai_Slack__slack_read_thread", "expect": ["reply_watch.py"]},
    # A scheduled task is copied to durable workspace state the moment it is created or deleted, so a
    # session restart cannot silently drop a promised resume (bin/scheduled_tasks.py).
    {"event": "PostToolUse", "tool": "CronCreate", "expect": ["scheduled_tasks.py"]},
    {"event": "PostToolUse", "tool": "CronDelete", "expect": ["scheduled_tasks.py"]},
    {"event": "PostToolUse", "tool": "CronList", "expect": ["scheduled_tasks.py"]},
    {"event": "PostToolUse", "tool": "mcp__x__SkillSearch", "expect": []},
    {"event": "SessionEnd", "tool": None, "expect": ["retro-trigger-log.sh", "session-reaper.py"]},
    # A forgotten link is added to the reply while it is shown; nothing is refused.
    {"event": "MessageDisplay", "tool": None, "expect": ["link-display.sh"]},
    # Matcher-less like SessionStart, so every UserPromptSubmit hook fires on every prompt.
    {"event": "UserPromptSubmit", "tool": None,
     "expect": ["task-intake.sh", "intent-ledger.sh", "scheduled_tasks.py", "decision_ledger.py", "obligations.py", "work_queue.py", "stop_blocks.py", "supervisor.py", "repo_freshness.py", "scenario-handoff-guard.py", "merge-record-guard.py",
                "config-branch-gate.py", "worker_liveness.py", "routing_check.py"]},
    # Infrastructure wake wording retains the same prompt hook route as worker reports.
    {"event": "UserPromptSubmit", "tool": None, "prompt": "SESSION WAKE [fleet]: check machine load before dispatch",
     "expect": ["task-intake.sh", "intent-ledger.sh", "scheduled_tasks.py", "decision_ledger.py", "obligations.py", "work_queue.py", "stop_blocks.py", "supervisor.py", "repo_freshness.py", "scenario-handoff-guard.py", "merge-record-guard.py",
                "config-branch-gate.py", "worker_liveness.py", "routing_check.py"]},
    # Only current-turn human-answer and unexhausted native connector-ladder checks may interrupt Stop.
    {"event": "Stop", "tool": None, "expect": ["obligations.py"]},
    # SessionStart hooks carry no matcher, so every one of them fires on every session. Pinned
    # because the list grows, and a hook added to the wrong event silently never runs.
    {"event": "SessionStart", "tool": None,
     "expect": ["agent_runtime.py", "config-status.sh", "session-connectors.sh", "orphan-worker-sweep.sh",
                "port-registry-sweep.sh", "session-identity.sh", "repo_freshness.py", "worktree-freshness.sh", "session-reaper.py",
                "scheduled_tasks.py"]},
]

# The merge guard reads every Bash call: a merge of a followed repository passes only with a check result for exactly its
# commit (hooks/merge-record-guard.test.py drives those). Nothing is followed here, so a merge passes; so does a ready message.
for case in HOOK_ROUTING:
    if case['event'] == 'PreToolUse' and case['tool'] == 'Bash':
        case['expect'].append('merge-record-guard.py')
HOOK_ROUTING += [
    {"event": "PreToolUse", "tool": "Bash",
     "expect": ["work-resource-guard.sh", "background-process-guard.py",
                "secret-echo-guard.py", "process-kill-guard.py", "capacity-timeout-guard.py",
                "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py", "detached-job-guard.py",
                "merge-record-guard.py"],
     "tool_input": {"command": command}, "decides": {"merge-record-guard.py": decision}}
    for command, decision in (
        ("gh api graphql -f query='mutation { enqueuePullRequest(input: {pullRequestId: \"x\"}) { clientMutationId } }'", "deny"),
        ("gh pr merge 2076 -R fixture/unfollowed --match-head-commit " + "5" * 40, "allow"),
        ('hc send t1 "ready: merge #2076 at 566ec260b (CI green, landing gate 16/16)"', "allow"),
        ('echo "gh pr merge 2076"', "allow"),
    )
]
# The foreground-wait guard: in an orchestrator session a foreground long wait (gh run watch, hc wait,
# a build) is denied and the background form passes; outside one (no session mark, as here) it passes
# (hooks/foreground-wait-guard.test.py drives the orchestrator side). UserPromptSubmit and PostToolUse
# Skill mark the session when it takes the orchestrator role.
HOOK_ROUTING.append({"event": "PreToolUse", "tool": "Bash",
                     "expect": ["work-resource-guard.sh", "background-process-guard.py",
                                "secret-echo-guard.py", "process-kill-guard.py", "capacity-timeout-guard.py",
                                "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py",
                                "detached-job-guard.py", "merge-record-guard.py"],
                     "tool_input": {"command": "gh run view 1 --exit-status"},
                     "decides": {"foreground-wait-guard.py": "allow"}})
# `gh run watch` asks GitHub about 170 times a round, so it is refused in every session.
HOOK_ROUTING.append({**HOOK_ROUTING[-1], "expect": list(HOOK_ROUTING[-1]["expect"]), "tool_input": {"command": "gh run watch 1 --exit-status"},
                     "decides": {"foreground-wait-guard.py": "deny"}})
# The view guard: nothing an agent runs moves what Simon is looking at; with no transcript here there is no ask of
# his, so every view change is denied (hooks/view-focus-guard.test.py drives his "show me X").
for case in HOOK_ROUTING:
    if (case['event'], case['tool']) == ('PreToolUse', 'Bash'):
        case['expect'].append('view-focus-guard.py')
HOOK_ROUTING.extend({"event": "PreToolUse", "tool": "Bash", "expect": ["work-resource-guard.sh", "background-process-guard.py",
                                "secret-echo-guard.py", "process-kill-guard.py", "capacity-timeout-guard.py",
                                "formatter-scope-guard.py", "check-cache-guard.py", "headless-agent-guard.py",
                                "detached-job-guard.py", "merge-record-guard.py", "view-focus-guard.py"],
                     "tool_input": {"command": command}, "decides": {"view-focus-guard.py": decision}}
                    for command, decision in (
                        ("herdr-app do agent.focus --terminal t7", "deny"),
                        ("""herdr-app do tab.new '{"name":"logs","focus":false}'""", "allow"),
                        ("open report.pdf", "deny"), ("open -g report.pdf", "allow")))
for case in HOOK_ROUTING:
    if ((case['event'], case['tool']) in {('PreToolUse', 'Bash'), ('PostToolUse', 'Skill')}
            or case['event'] == 'UserPromptSubmit'):
        case['expect'].append('foreground-wait-guard.py')

# Connector-first is orthogonal to the existing Bash and navigation checks above.
for case in HOOK_ROUTING:
    if case['event'] == 'PreToolUse' and (case['tool'] in {'Bash', 'Agent', 'Task'} or
            case['tool'] == 'mcp__chrome-devtools__navigate_page'):
        case['expect'].append('connector-first-guard.py')

HOOK_ROUTING += [
    {'event': 'PreToolUse', 'tool': tool,
     'expect': ['work-resource-guard.sh', 'connector-first-guard.py'],
     'tool_input': {'url': 'http://127.0.0.1:3000/app'},
     'decides': {'connector-first-guard.py': 'allow'}}
    for tool in ('mcp__claude-in-chrome__navigate', 'mcp__chrome_devtools__new_page',
                 'mcp__playwright__browser_navigate', 'mcp__playwright__browser_launch')
]
HOOK_ROUTING += [
    {'event': 'PreToolUse', 'tool': tool, 'expect': ['connector-first-guard.py'],
     'tool_input': {'prompt': 'Inspect our app preview at http://localhost:3000'},
     'decides': {'connector-first-guard.py': 'allow'}}
    for tool in ('Agent', 'Task')
]

# The orchestrator walk guard reads every prompt, every Bash call (an hc run brief) and every Agent/Task spawn.
# Outside an orchestrator session (no mark, as here) it passes; hooks/orchestrator-walk-guard.test.py drives
# the orchestrator side: a spawn that sets up a walk for Simon is denied and the prompt gets Reviewer context.
for case in HOOK_ROUTING:
    if ((case['event'] == 'PreToolUse' and case['tool'] in {'Bash', 'Agent', 'Task'})
            or case['event'] == 'UserPromptSubmit'):
        case['expect'].append('orchestrator-walk-guard.py')
HOOK_ROUTING += [
    {'event': 'PreToolUse', 'tool': tool, 'expect': ['connector-first-guard.py', 'orchestrator-walk-guard.py'],
     'tool_input': {'prompt': 'Set up the local stack for PR #2038 so Simon can test the happy path'},
     'decides': {'orchestrator-walk-guard.py': 'allow'}}
    for tool in ('Agent', 'Task')
]
# A message to another lead's worker through the session tool is that lead's; outside an orchestrator session (as here) it passes.
HOOK_ROUTING += [{'event': 'PreToolUse', 'tool': 'SendMessage', 'expect': ['orchestrator-walk-guard.py'],
                  'tool_input': {'to': 'some-worker', 'message': 'go on'}, 'decides': {'orchestrator-walk-guard.py': 'allow'}}]
# A read of a live system through MCP belongs to an area lead; outside an orchestrator session (as here) it passes.
HOOK_ROUTING += [
    {'event': 'PreToolUse', 'tool': 'mcp__' + name + '__execute_sql', 'expect': ['work-resource-guard.sh', 'orchestrator-walk-guard.py'],
     'tool_input': {}, 'decides': {'orchestrator-walk-guard.py': 'allow'}}
    for name in ('supabase', 'posthog')
]
# The mainstream-first guard reads every Bash call and every Edit/Write/MultiEdit: a new config-repo utility
# under bin/, hooks/ or scripts/ without a structured `mainstream:` receipt is denied;
# an added dependency, an install command or a session's first uncapped heavy run gets a note only
# (hooks/mainstream-first-guard.py, references/code-best-practices.md § Mainstream first).
for case in HOOK_ROUTING:
    if case['event'] == 'PreToolUse' and case['tool'] in {'Bash', 'Edit', 'Write', 'MultiEdit'}:
        case['expect'].append('mainstream-first-guard.py')
HOOK_ROUTING += [
    {'event': 'PreToolUse', 'tool': 'Write',
     'expect': ['memory-durability-guard.py', 'worktree-path-guard.py', 'mainstream-first-guard.py'],
     'tool_input': {'file_path': '/nonexistent-mf/.agents/bin/' + name, 'content': content},
     'decides': {'mainstream-first-guard.py': decision}}
    for name, content, decision in (
        ('retry_helper.py', 'import time\n', 'deny'),
        ('retry_helper.py', '# mainstream: tenacity, 8.8k stars, https://github.com/jd/tenacity\n', 'deny'),
        ('retry_helper.py', '# mainstream: ' + json.dumps({
            'capability': 'routing fixture', 'option': 'Python stdlib', 'selected': 'Python stdlib',
            'adoption': {'kind': 'official', 'value': 'Python Software Foundation',
                         'source': 'https://docs.python.org/3/library/'},
            'maintenance': {'event': 'fixture maintainer release',
                            'at': date.today().isoformat(),
                            'source': 'https://www.python.org/downloads/'},
        }) + '\n', 'allow'),
        ('retry_helper.test.py', 'x', 'allow'),
    )
]
# The quota soft stop and resume (bin/quota_resume.py): every prompt, session start and tool result reads the
# stored usage reading; PreToolUse on Agent, Task and Bash denies new heavy work past the threshold; StopFailure
# on rate_limit checkpoints a session that hit the hard limit mid-turn.
for case in HOOK_ROUTING:
    if (case['event'] in ('UserPromptSubmit', 'SessionStart', 'PostToolUse')
            or (case['event'] == 'PreToolUse' and case['tool'] in ('Agent', 'Task', 'Bash'))):
        case['expect'].append('quota_resume.py')
HOOK_ROUTING += [
    {"event": "StopFailure", "tool": "rate_limit", "expect": ["quota_resume.py"]},
    {"event": "StopFailure", "tool": "server_error", "expect": []},
    {"event": "Notification", "tool": "permission_prompt", "expect": ["orchestrator_log.py"]},
    {"event": "Notification", "tool": "idle_prompt", "expect": []},
    {"event": "PreToolUse", "tool": "Agent", "expect": ["quota_resume.py", "connector-first-guard.py",
                                                       "orchestrator-walk-guard.py", "worktree-path-guard.py"]},
]

for case in HOOK_ROUTING:
    if case['event'] in ('PreToolUse', 'PostToolUse') and case['tool'] == 'Bash':
        if 'worker_liveness.py' not in case['expect']:
            case['expect'].append('worker_liveness.py')
# The outbound-message guard also reads every Bash call: a delegated `codex exec` send waits on a cite of Simon's
# own bound ask while a relayed send instruction is pending (bin/ask_binding.py).
for case in HOOK_ROUTING:
    if case['event'] == 'PreToolUse' and case['tool'] == 'Bash' and 'outbound-message-guard.py' not in case['expect']:
        case['expect'].append('outbound-message-guard.py')
# Connector-first context also reaches browser tools before navigation or a URL is available.
HOOK_ROUTING += [
    {'event': 'PreToolUse', 'tool': tool, 'expect': ['work-resource-guard.sh', 'connector-first-guard.py'],
     'tool_input': {}, 'decides': {'connector-first-guard.py': 'allow'}}
    for tool in ('mcp__chrome-devtools__list_pages', 'mcp__claude-in-chrome__read_page',
                 'mcp__playwright__browser_snapshot', 'mcp__cua_repl__js')
]

# Dependency wait advice runs on native and Claude worker-dispatch channels without denying the tool.
HOOK_ROUTING += [
    {"event": "PreToolUse", "tool": tool,
     "expect": (["quota_resume.py", "connector-first-guard.py", "orchestrator-walk-guard.py"]
                if tool in ("Agent", "Task") else []) + ["merge-record-guard.py"],
     "tool_input": ({"cmd": 'hc send t1 "#42 is queued. Wait for #42 to merge."'} if tool == "exec_command"
                    else {"message" if tool == "spawn_agent" else "prompt":
                          "Dependency #42 is queued. Wait for #42 to merge, then adapt."}),
     "decides": {"merge-record-guard.py": "allow"}}
    for tool in ("Agent", "Task", "spawn_agent", "exec_command")
]

for case in HOOK_ROUTING:
    if case['event'] == 'PreToolUse' and case['tool'] in ('Agent', 'Task'):
        if 'merge-record-guard.py' not in case['expect']:
            case['expect'].append('merge-record-guard.py')
        if 'worktree-path-guard.py' not in case['expect']:  # a helper is started in the worktree it edits
            case['expect'].append('worktree-path-guard.py')

# Connector results and failed/denied calls share the same ladder; Stop checks only premature blocked claims.
for case in HOOK_ROUTING:
    if (case['event'] in ('Stop', 'SessionStart', 'SubagentStart') or
            case['event'] == 'PostToolUse' and case['tool'] and
            __import__('re').search(r'mcp__.*|Bash|exec_command|Edit|Write|apply_patch', case['tool'])):
        if 'connector-first-guard.py' not in case['expect']:
            case['expect'].append('connector-first-guard.py')
HOOK_ROUTING += [
    {'event': event, 'tool': 'mcp__fixture__slack_send_message', 'expect': ['connector-first-guard.py'],
     'tool_input': {}}
    for event in ('PostToolUseFailure', 'PermissionDenied')
]
# A refused `hc send` fails the Bash call, so only the failure event sees a worker's lost report.
HOOK_ROUTING += [{'event': 'PostToolUseFailure', 'tool': 'Bash', 'expect': ['connector-first-guard.py', 'worker_liveness.py'],
                  'tool_input': {}}]
HOOK_ROUTING += [{'event': 'SubagentStart', 'tool': None, 'expect': ['connector-first-guard.py']}]


# Native exec_command is adapted to Bash by the Codex runtime. This advisory
# subscription sees all tool results and returns immediately for unrelated sessions.
for case in HOOK_ROUTING:
    if case['event'] in ('UserPromptSubmit', 'SessionStart', 'PostToolUse', 'Stop', 'SessionEnd'):
        case['expect'].append('machine_allocator.py')


# Every tool result can deliver a previously refreshed attention footer. Only relevant
# work/handback transitions schedule enrichment inside the advisory producer.
for case in HOOK_ROUTING:
    if case['event'] == 'PostToolUse':
        case['expect'].append('obligations.py')
