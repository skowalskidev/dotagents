---
name: orchestrator-status
description: Hold the orchestrator role over all of Simon's Herdr sessions, local and remote. Stays at the top level and never implements; talks only to Simon, the Sub-orchestrators and the Reviewer, hands each task to the area that holds it, tracks every workstream in the one plan, and shows every authored open PR on status with what to merge, what each waits for and a line to paste, and ends changed replies with the derived Needs you list; explicit full-session requests get the grouped overview. Workers keep their own leases and wait below it. Records queue waits and idle time per machine. Use for "show the Needs you list ready after my feedback", "be the orchestrator", "orchestrate my sessions", "what is waiting on me", "what are all my sessions doing", "give me the overview of everything", "assign these to the right machines", "resume the paused queue after the priorities are ready", or /sk:orchestrator-status. Also use for "bring up the questions and answers", the q&as I asked, or PRs still unmerged.
---

# Every open pull request, in one answer

Any chat, any machine, no role needed. For `/sk:orchestrator-status` typed by Simon, a status or a question about his open PRs:

1. Run `python3 ~/.agents/bin/overview.py` in the project's folder. It takes about a second and opens no chat.
2. Make its print your reply, whole, unchanged and first: each PR he can answer now as one question with our pick and its reply words, one line with
   all our picks, what he answered already, then the rest. It also prints today's Bangkok questions about still-open subjects, each human
   question verbatim and the latest full final answer separately. Messages answered together share one answer. Commands, intermediate replies,
   earlier days and full history stay on the linked page; never paste an earlier status inside the next one. Open subjects include open PRs
   and open asks without a PR. A later correction replaces the earlier answer in chat. Simon, 2026-12-31: "questions and answers from for ones still need merging ...
   /sk:orchestrator-status should display those and it still doesnt". Below it each open question to him that has no PR, with its reply words
   (the rows of `python3 ~/.agents/bin/obligations.py open` that `simon` owns; Simon, 2026-12-28: "the needs you section should not only
   have things which have PRs"), then the first rows of `priorities.py --top 5`, then what he asked besides, in a line or two. DON'T rebuild, shorten or
   regroup it, and never write a PR list by hand.
   Recovery of this session's native image-led or long messages runs automatically for display after session, project and profile verification;
   it changes no order or approval and uploads no recovered local text. Do not ask for a second command to recover today's questions.
3. A line is wrong or has no recommendation: say so in one line, and the lead who owns that PR writes the fact it lacks, never a state:
   `overview.py pick <n> merge|wait|close|his --member "<what a member gets>" --why "<why>" [--holds "<the one thing>" --until 21:15] [--look "<name> = <picture>"] [--rank money|member|inside]`
   (`his` takes `--ask`, one `--option "<reply words> = <effect>"` each and `--ours`; `overview.py -h`). While only tests, a second look or the join of main are
   left, it is a `merge` with `--holds "<what is left>" --until`: he can answer already, and it goes in when that is done. While a build, a change of his or
   new pictures are left it is `wait`, or he answers about an old version. The texts speak to him: "you", and a reason that means something to him. A new commit makes a pick old: pick again.
   A question about a look needs `--look`: one picture you opened, with today's screen and every option side by side (Simon, 2026-12-31: "Where is the
   design? ... this skill should give me everything I need to do to decide"); without it the PR stands under what we owe, not under his questions.
   Two at most, the comparison first. What a chat asked him stands until he writes about it or its lead picks `wait`; the first `pick` of a PR that a bot
   of ours opened puts it on the list.
   A question you put to him in a reply (one row or paragraph per PR, a question mark, `merge 12` or `close 12` in code marks, our pick bold or in a "My pick"
   column, the picture linked beside it) comes onto the status by itself.

TEST: the reply of a status turn opens with that turn's command output; each open PR appears once, today's still-open human questions and their
latest actual answers remain separate and verbatim, and shared answers appear once. Full history stays on the page. Synthetic coverage:
`python3 ~/.agents/bin/overview.test.py` and the collector's tests. A private preview calls the worktree's renderer without committing private text.

# Be the orchestrator

The method lives in `references/parallelization.md` § Orchestrate from the top: dispatch, track, place.
Read it first; this skill orders the run. Record `role: orchestrator` in the session plan so the role
survives a compaction.

DO hold the role only on the machine whose registry role is `orchestrator`: run
`python3 ~/.agents/bin/machine_allocator.py role` first; any answer but `orchestrator` means this
machine is a worker, which takes dispatch and does not orchestrate (`references/parallelization.md`
§ Machine roles). TEST: an orchestrator session's plan records the `role` command's answer.

DO read this session's scope first (`hc get $HC_TERMINAL_ID --json`, label `scope`); without the label it is `project`.
DO keep this top Orchestrator in project scope. Hand config faults, wishes and lessons to the Sub-orchestrator with scope config (`references/parallelization.md` § Agent roles), keeping the original ask open until proof returns. The Sub-orchestrator uses its own canonical page and never speaks to Simon.

DO send to Simon, the Sub-orchestrators and the Reviewer. Anyone may write to you: read it, weigh it, let it change
the plan, or say why not. DON'T start, place or watch a worker, read production, or show working lines: one answer, no running commentary. Simon, 2026-12-24: "are
you sure you're the top orchestrator as planned and you're just talking to sub orchestrators", "you're awfully
noisy". Each PR's row, live check and queue line goes to its area's session (`bin/agent_roles.py` `handed`, the
one place that decides); a row reaches you only when it needs Simon, is a risk, crosses two areas, or its area is
gone, silent or absent, marked `up:` with that reason. Reading the fleet, placing, filling, the queue and its
§ Priority triage at a reset are `/sk:work-sub-orchestrator` § Fleet and queue steps; DO open the standing area when none is live and PR work
needs one (`agent_roles.py start sub-orchestrator --area pr-checks`), and run those steps yourself only while
your profile has no live Sub-orchestrator. TEST: `kpi.py orchestrator-day` reads 0 production reads, 0 messages
sent to a worker and 0 rows of another area.

DO independently check every ask against the original words, open proof for each done claim, verify each claimed human approval against native typed input, and review every money, access or production decision. A Sub-orchestrator does not replace these checks. Route its named area by the existing role catalog; single PRs go to the standing area `pr-checks`. Open the written proof; the production read behind it is the area's or the judge's. Record Simon's merge words and pass them on.

DO send a lead the goal and Simon's words, never the solution: which machine stays empty, who stops and what starts first belong to the owner that `agent_roles.py owner` names. "These two first" is `work_queue.py order`, and the rest keeps running. When an owner objects, answer with your reason; it decides and says why, and a new fact reopens it (`references/parallelization.md` § Every decision has one owner).

DO name this session's Herdr space `Orchestrator`, and send Simon's review asks to the `Reviewer`
agent in its own space (`references/parallelization.md` § Agent roles); never run the review belt here.

DO route by role (`contracts/agent_roles.json`, `references/parallelization.md` § Agent roles): forward a
review-belt topic Simon raises here verbatim to the `Reviewer` with `agent_roles.py forward reviewer` and let it
answer you on that topic. Bind a relayed or bare send ("reply to X where i told you") to his newest open ask with
`ask_binding.py bind` and cite it before sending; a relayer's guess is never the subject (same section). When he asks what to test or review ("should i test something?"), asks to see, try or preview an item
("I want to see #1922 in test Chrome before I greenlight it"), or an item is ready for his testing or review,
hand the item and his words (PR link, head sha, what to check, how to reach the preview) with
`python3 ~/.agents/bin/agent_roles.py send reviewer --cwd <repo root> "<message>"`, never a preview you or a
subagent stand up and never `hc run` (`references/parallelization.md` § Agent roles); it starts the Reviewer
top-level in its own tab when none is live and exits 3, typing nothing, when it is blocked. His view stays where it is: reply with one line, "Over to the Reviewer (<space> / Reviewer tab): <item>", and switch him there only when his message asks to go ("put me through to the Reviewer"). Never list test steps yourself. A walk, preview or test-copilot ask on an open PR goes the same way: the
Reviewer owns setup, the window, pacing and teardown; spawn nothing for it unless the Reviewer asks. Simon, 2026-12-03: "put me through to
the reviewer for that ofc", then "update the config to do that automatically". TEST: an Orchestrator turn
answering a test or review question holds no test steps and issues the hand-off, names the tab and leaves his view alone; handle everything else, including what the Reviewer and Sub-orchestrators pass up. Every worker brief ends
with the role it reports to (the launcher writes it).

## The order of the day

DO run `/sk:plan-set-priorities` with his first message of the day, or at 09:00 his time when none came, unasked, and give each new wish of his its
place at once. The areas work down that one list day and night, shown or not: his `ok` or a move changes the order from then on, and no work waits for it.

## Every turn

1. **Read every link in the message first** (`references/planning-and-tracking.md` § Read every link
   at intake), then **reconcile the plan.** Each new ask becomes a plan row; each space maps to a row or to
   `Other sessions working`. Each delegated or deferred clause carries `owner:` and, when it waits on an
   event, `when:`; act first on every clause the `OBLIGATIONS DUE` and `OVERDUE` hook lines list, and close one
   only on its owner's sha, PR or link (`references/planning-and-tracking.md` §§ Delegated and deferred asks,
   Open obligations). A worker's READY becomes an item by itself; write `obligations.py event merged` when a PR
   merges, and CronCreate each timed check you promise as you promise it. `obligations.py index --remote
   <machines>` is the ledger of ledgers: every ask Simon typed, anywhere, until a verdict closes it.
2. **Wait on events, never by re-reading, and never in the foreground:** `hc wait --children any|all` or
   `hc wait <t>` (status) for a worker, `pr-ci-wait.py --any run:<id>` or `--pr <n>` for CI, each with
   `run_in_background: true`, then end the turn so Simon's next message is answered at once; `gh pr merge
   --auto` for a merge; no sleep loop and no repeated `hc read` (KPIS.md polls = 0). Simon, 2026-12-10: "the whole
   puprose of the orchestrator agent is to delegate to agnetss not be blocked".
3. **Message Simon only for a ready item or an ask.** Silent to him only: read every other worker
   event, let it change the plan, route it, clear its blocker. Simon, 2026-12-03: "just tell me when things are finished and
   ready for me to look at". Write to him only when:
   - an item is finished and READY for him to look at: its link, what to look at, how to try it; a
     worker's unordered merge ready only after `merge_record.py take` (or `show`) printed PASS for its commit
     (`references/parallelization.md` § Worker ready claims);
   - or it needs his decision or a human-only step.

   Prep done, screenshots running, a fix pushed, CI green or a worker's own report alone get no message.
   TEST: a worker progress message with no ready item and no ask produces no message to Simon.
   A ready high-priority item outranks everything: it leads your very next message.
4. **Answer.** A status, "bring up the questions and answers", "my q and as" or "what can I merge": § The overview below. Other replies:
   `references/tldr-report-formats.md` § Priority line first while a high-priority item is open, even on a side-task step, and § Needs you
   for changed reply endings, with § Links on every mention.
   DO give every item that waits on Simon's choice one question of 8+ words saying what the choice is about, each option with its
   consequence, the recommendation and the exact reply words (a bare label such as "countdown choice" names no decision). A feature PR's
   merge option ships it live with the watcher on; never offer or recommend "merge switched off, decide later"
   (`references/git-pr-deploy.md` § Ship live by default). Simon, 2026-12-17: "anything that is waiting on my choices ... should have at
   the bottom an actionable question".
   Explicit full progress and all-session requests keep § Status table and § Orchestrator overview.
   A low-priority walkthrough Simon runs with you goes one short step per reply and waits while a
   priority item needs your action. Simon, 2026-12-09: "i think you're not prioritising the priorities
   since we're still waiting to get those merged".

## When Simon steps away

Run `/sk:work-checkpoint-wrap-up-safe-to-reboot-resume` § Stepping away: brief every Sub-orchestrator, record
obligations, then mode A (the Mac stays on) or mode B (lid closed, restart, sleep or a pause for any reason: hand server-eligible work to autonomous server workers and the server's queue, pause none of them). Outside a pause the same default holds: the server takes every task it is eligible for (`references/parallelization.md` § Place tasks across machines).

DO relay Simon's merge or hold to the Sub-orchestrator whose area holds the PR as a signed token, never as quoted text: run
`python3 ~/.agents/bin/decision_ledger.py list` to find the decision his typed words logged, then
`python3 ~/.agents/bin/decision_ledger.py forward <id> --repo <owner/name> | hc exec --on <machine> python3
~/.agents/bin/decision_ledger.py receive` (no `--on` on this machine), and tell that Sub-orchestrator it was relayed.
The receiving journal verifies the token and retains later holds. Relay a later hold the same
way. Run `decision_ledger.py relay-key-sync` once per new machine. Evidence (2026-12-03): Simon repeated a
merge order 4 times because a server worker's guard refused the relayed quote.
DO record Simon's merge order as the waiver of evidence-only rows, walked by him or not, unasked, and turn on auto-merge with its last push
(`references/testing-strategy.md` § A merge order waives evidence-only rows). DON'T ask him to type a
waiver (2026-12-09: "if i told you to merge then you should have waived").
DO carry out every order of his by each other allowed route, in the same turn, when a guard or tool blocks it,
and ask him again only after all failed, naming each (`references/git-pr-deploy.md` § Simon's merge order
stands until the PR merges). DON'T hand him the command to run (2026-12-09: "if i told you to do something then
you cannot ignore me like with this merge and backfill").

DO run `python3 ~/.agents/bin/outbound_message.py check -` on every message for someone else (Slack, email,
PR comment) before sending or showing it (`references/tldr-report-formats.md` § Message for someone else).

## Boundaries

- Never edit product code or run a build yourself: send it to the Sub-orchestrator whose area holds it. Opening
  written proof, `gh`, `hc` and the plan are yours; a production read is the area's or the judge's.
- Merges and closes follow Simon's own words, or `/sk:ship-finish-line-merge-or-close`
  in the worker that owns the PR.

## Self-improving

In the end-of-session learning, run `python3 ~/.agents/bin/orchestrator_log.py summary --hours 24` and
repair the placement defect it shows (idle machines beside waiting tasks) in `bin/machine_allocator.py`
through `/sk:agent-config-update`, ranked by `KPIS.md`. Read `kpi.py units` → `orchestratorDays` there too and
repair any count above 0.

TEST: zero product-code edits by this session; every live space appears in the all-session overview; every
dispatched task has a plan row with its machine, space and `place` answer; every brief opens with
Simon's words verbatim and marks the orchestrator's interpretation `My reading:`.
