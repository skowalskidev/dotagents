# Research — open every run with it

Reference catalog entry — load on demand. Source harness: `full-detailed-workflow`.

**Every workflow run opens with a research pass, before planning and before any code.** Simon should
never have to ask for it separately; asking is the signal it was already skipped.

## What the opening pass answers

Simon's words, 2026-12-19: "double check design decisions eg building from scratch versus using a library and even the
library choice".

1. **Has this already been solved, and by what?** A pattern, a library, a platform feature. The worst
   outcome is hand-building something the platform now ships.
2. **What is the current shape of the thing being touched?** Versions, deprecations, breaking changes
   since training. Never answer a version, price, limit or API shape from memory.
3. **What do people who did this hit?** The failure modes are in issue trackers, not in docs.

## Source order, most trusted first

0. For a way we may already have (a tool, a connection, a setup, a process): the page of this config or project that owns it, found by a search
   over `references/` and `docs/`. Name it in the answer. A better way changes that page on evidence, with the old way and the reason in the
   commit; it is never decided beside it in a chat. (On 31 Dec 2026 two leads and two judges weighed how a new machine should reach the shared
   database, asked Simon twice and picked a detour; its page had held the answer since 27 Dec, and no step of the machine setup named it.)
1. The vendor's own docs and changelog for the thing being used.
2. The project's own issue tracker — where "documented but broken" lives, and the single highest-value
   source when behaviour contradicts the docs.
3. High-adoption repositories doing the same thing, read as evidence rather than as instruction.
4. Community write-ups **only to find candidates**. Never cite one. Verify what it claims against the
   primary source, and if that fails, the claim does not exist.

**The same bar applies to a SOLUTION adopted from research** (moved from
`rules/engineering-standards.md` § Choose mainstream), not just to a tool — a pattern, a
workaround, a config, a technique. Prefer the community-proven answer (heavily upvoted, officially
documented, or from a high-adoption project) over a clever fix from an obscure or low-star source.
Read SEVERAL sources before settling, and prefer the vendor's own docs over a blog restating them.

Date-stamp anything version-sensitive. `rules/process.md` owns the rule this pass leans on and does not
restate: research before the second retry.

## Claims about third parties

`rules/process.md` points here. Whenever I'm making a factual claim about someone else's product (a
comparison table, pricing, "they don't support X"), the claim has to be defensible.
DO verify a claim about how a vendor's product behaves against the vendor's own page BEFORE building
on it, whoever made it: Simon, a teammate, a Slack thread, a message posted by a bot or another app,
a prior agent or an earlier session. A relayed claim is a candidate, never a design premise. When the
vendor's page is silent, label the premise unverified in the plan and ask the vendor's support or
test it free before a commit depends on it.
DO check the owner's docs before APPLYING an operational practice too, unasked, and cite them in the
same reply: git and GitHub hygiene (pruning, archiving, deleting branches, tags or remotes), dependency
and security updates (Dependabot, lockfiles, alerts), and any cleanup or migration step. TEST: each
such step in a hand-back names its source (the fix for Simon asking "verify best most popular
practices" four times in one session about leftovers, remotes and a Dependabot PR).
DO cite one platform owner's page per target platform before stating any mid-session recommendation
(UX, copy, data, animation, store or console steps), not only in a plan: Apple's page for an iOS
choice, Google's for Android. TEST: no recommendation for an iOS-first choice rests on a Google page
alone (the fix for an iOS animation call backed by an Android guideline).
TEST: every vendor-behaviour premise a commit or plan rests on cites the vendor page it was checked
against, or carries an `unverified` label. (the fix for a Slack thread claim that saved payment
dispute drafts stop the vendor's automatic dispute submission; it became a commit's premise, the
vendor's docs and support refuted it, and the commit was reverted.)
- **Primary sources only.** The vendor's own pages. The blogs that dominate these search results are
  affiliate content recycling each other and are not citable.
- **Check ALL of their surfaces before asserting a negative** — pricing page, docs, help centre, FAQ
  (the fix for a "they publish no rate" claim that was in their help centre).
- **Date-stamp it and reconcile the arithmetic** against the vendor's own stated figures.
- **A claim that flatters us is the dangerous one.** A stale "competitor costs $50–$110" that was
  really $39 is the error a competitor notices. Check those hardest.
- **Never hyperlink a competitor** from our own comparison. Cite as plain text; if a link is genuinely
  needed, it carries `rel="nofollow"`.
- If the honest number loses, say so or drop the row. Pages that concede where a competitor wins
  convert better, and an unbeatable-looking table is the one readers go and disprove.


## Verify before answering

Simon's words, 2026-12-19: "so basically fix the conflict always doublecheck and verify or just verify from the beginning
well such that you give accurate answers".

`rules/communication.md` points here. The first answer Simon gets is the one he acts on, so it is
verified before it is sent, the Chain-of-Verification pattern: draft, check each claim independently,
then answer ([Dhuliawala et al., ACL Findings 2024](https://arxiv.org/abs/2309.11495)).

**DO rest every count, estimate, repo fact, sent "never" or "ready to merge", recommendation and step
asked of Simon on a read made THIS turn at the claim's primary source,** or prefix the line `guess:`:

| Claim | Primary source |
|---|---|
| state of code, a PR, a switch or a setting | the file, `gh`, the live config or data row, read now |
| what users or payments did | production data through a resolved connector route (`rules/connectors.md`) |
| how a vendor behaves, what it needs from a human | the vendor's own docs (§ Claims about third parties) |
| which package or approach is best | `/sk:meta-verify-best-most-popular-approaches-online` |

**DO check a claim that drives Simon's call a second, independent way** (one that could show it wrong:
who is counted and from which day, not the total again; what people saw, not the code or the PR text; for a cause, the case without
it) before it reaches him, and name both reads in one line. The state of code, a PR or a switch needs only its own source.
Absence, timing and count claims also follow `references/code-best-practices.md` § Claims from complete reads.
**DO treat a worker's or teammate's report as a candidate, never a read:** before relaying its inference
as fact or recommending an irreversible step on it ("lock in", "delete", "merge"), re-read the claim at
its source and check what else depends on it (the thing being locked in may be another test's mechanism).
**DO prove no agent route exists before asking Simon for a step:** read the vendor's docs for whether
the step is needed at all and for an API that does it, run `connector_registry.py resolve <capability>`,
then ask only what no route can do, naming both reads.
**DO run, for every build-vs-library or library pick, the verify skill and a refutation pass**
(the candidate's known issues, limits and alternatives, its GitHub issues) BEFORE recommending; a
recommendation that depends on a trial waits for the trial's result.
**DON'T** flip a recommendation across replies without a new read: each flip is a correction.

`bin/answer_verification.py replay` supports explicit review of past answers. Stop saves only a new call or step without a read and a vendor step without its docs, silently, for the next independently started person-facing turn. Each kind arrives once, expires after 24 hours or a read of the same thing, and never starts a turn. Write to him about it only if it was wrong, inside a reply already owed.
`bin/stop_blocks.py` retains native held-turn records and counts them by reason in the background.
`bin/kpi.py` measures the outcome: `quality.correctedAnswerRate` and `quality.unneededHumanSteps` (`KPIS.md`).
TEST: a replay of a session through `answer_verification.py replay <transcript> <line>` catches each
answer later corrected (the fix for four first answers in one session: a worker's "nobody is dealt in"
relayed with a "lock in" pick while the test ran at 50/50, a lock-in that would have broken a live test,
a "check the vendor setting yourself" step the vendor's docs made unnecessary, and a package recommended,
then reversed three times, before its trial ran).


## Act only on what is shown

Simon's words, 2026-12-31: "I mean in general, make sure that you do not make haste decisions and that you do not act on false positive
conclusions and instead make sure that things are correct and your conclusions are correct before you act on them".

`guess:` covers what you say; this covers what you do. The method is the one of
[Google's SRE book](https://sre.google/sre-book/effective-troubleshooting/): a possible cause is a hypothesis, tested until it is ruled in or out, and
"correlation is not causation".
**DO name, before you change anything because of a cause, what you would see if it were wrong, and look at exactly that:** run the same thing again,
read the log of that minute, take the suspect away and see whether the fault stays. A shown cause has a reading that fits it and no other cause you know of.
**DO keep going as before while the cause is open,** say "cause open" and measure at the next chance. A cause another agent hands you is open until you
have seen its reading.
**DO end a harm that grows while you look** (money, data, access) with the smallest step that can be taken back, and say that it answers the harm, not a
cause. A confirmed drop after a deploy is such a harm (`references/git-pr-deploy.md`
§ Guarded rollback authority).
**DON'T let a careful-sounding step in by the back door:** a limit, a pause, a slower start or an extra check "to be safe" is acting on the guess too.
EXAMPLE: a shared machine restarted while our tests ran on it, and its log named no cause. It got limits at once and he was told that we had very
likely caused it. The same tests ran there an hour later without any limit and nothing happened. The right first step was that second run.
TEST: limits, stops, reverts and messages whose reason is a cause nobody has shown = 0.

## How much checking a question gets

Simon's words, 2026-12-26: "make the config use this skill by default when needed i.e. it cannot be used too often otherwise everything is
going to be always slowed up and over analysed" / "any agents and sub agents in the cofnig can use it too".

| Level | When | What |
|---|---|---|
| None | a fact in the repo, a status, a merge or send order, a choice already in the design or decided before | read the source, answer |
| One look | a pick that is easy to undo: a label, a default, an order of steps, a small tool setting | one owner's page, its link beside the pick; at most 2 searches |
| Full check | a pick that is new here AND hard to undo or seen by every user: a library, a service, a data shape, a price or paywall pattern, a rule all agents follow | `/sk:meta-verify-best-most-popular-approaches-online`, once |

Who checks: the agent that recommends, before the pick reaches Simon. A lead writes the pick and its link into the brief; a worker builds
on it and checks only a new choice of its own. A reader or judge tests the finished pick and never starts a second search round for it.

- DO reuse a check: look in the plan's decisions and the pull request first. The same choice is checked once, not once per agent.
- DON'T run the full check because a question ends in "right?". EXAMPLE: "should we merge now?" gets none; "should this say $/$ saved?"
  gets one look; "should we move to a database?" gets the full check.
- DO say in one line which level a pick got when Simon asked for a check and got less than the full one.

`bin/skill_match.py` adds one hint line to a prompt that asks for a pick, briefs of workers included. It never holds a reply. His own
"/sk:meta-verify..." or "verify online" still gets the full check, always.
WHY: the owners do the same. The model decides per request when to search ([Claude Code](https://code.claude.com/docs/en/skills),
[OpenAI](https://developers.openai.com/api/docs/guides/tools-web-search), [Google](https://ai.google.dev/gemini-api/docs/google-search),
[GitHub](https://docs.github.com/en/copilot/concepts/customizations/agent-skills)), and effort grows with the question
([Anthropic](https://www.anthropic.com/engineering/multi-agent-research-system)). VS Code says a skill made available is
[not always picked](https://code.visualstudio.com/docs/agent-customization/agent-skills), hence the hint.
TEST: he adds the check by hand to under 3 in 100 of his messages (7 in 100 on 19 to 25 Dec), and no choice has two full checks.

## Independent judges for every evidence-based call

`rules/process.md` points here. Simon's standing instruction (2026-11-12): every decision and every
reading of source data gets judges from both model providers, without him asking.

DEFAULT: put a call before the panel when it moves money, access or data, or it is a verdict Simon
acts on: a build/refute verdict, a figure read from production data, a payment or attribution
reading, a security finding, an accept/refute of review feedback that changes stored or sent data.
NUMBER: at least 2 judges besides the author, one per provider: a fresh Claude subagent and OpenAI
through Codex on the ChatGPT subscription. A lookup with one primary-source answer (a version, a
flag, a file path) needs none, and neither does a Light change's build, review or ship verdict
(`references/testing-strategy.md` § Size the checks to the change): it moves no money, access or data.
A Hotfix diff's ship verdict takes one judge, from the provider that did not write it
(`references/testing-strategy.md` § Hotfix tier).
DO give each judge the raw evidence: the question, the query output, the source rows or files, the
primary-source links, and the written way of this config on it (§ Source order). DON'T give a judge the author's conclusion or another judge's answer before
it has written its own.
DO brief a design-fidelity judge with the inputs and pass bar in `references/workflow-loops.md` § Build
from a supplied design source; restate none of them here.
DO launch the OpenAI judge read-only from a Claude chat, with the brief on stdin:
`AGENT_ROLE=judge timeout 900 ~/.agents/bin/codex-launch.py -p --sandbox read-only < <brief file>`,
from inside the task's git checkout: Codex refuses an untrusted non-git cwd. For a data-only brief outside any
repo, run `cd /tmp && AGENT_ROLE=judge timeout 900 ~/.agents/bin/codex-launch.py exec
--skip-git-repo-check -C /tmp -s read-only -o <verdict file> - < <brief file>` and read `<verdict file>` after exit.
TEST: the judge's first launch completes (the fix for a data-only judge started from /tmp that failed with "Not
inside a trusted directory").
`AGENT_ROLE=judge` passes the provider guard for a read-only launch only; a writable launch is refused as a cross-provider worker.
From an OpenAI chat the Claude judge runs through `~/.agents/bin/claude-launch.py -p` with `AGENT_ALLOW_CROSS_PROVIDER=1`. Never use pal, an API key or any metered route for a judge.
DO pin a code judge to the change: pass the change's own checkout with `-C <worktree path>` (Codex
`--cd`) and name its head sha in the brief, telling the judge to confirm `git rev-parse HEAD` first.
DON'T let the judge inherit the launching shell's directory: `codex-launch.py review` refuses a run
with no `-C`, and one whose inline brief names shas none of which is that checkout's HEAD or `--commit`. TEST: every code verdict names the sha
it read, and that sha is the head under review (the fix for three PR reviews whose first judge round
read a stale checkout and reported the change as absent).
DO detect a judge's completion by its process exiting, then read its verdict ONLY from its final
message: the `-p` stdout (which prints only the final message, after exit) or, for a raw
`codex-launch.py exec`, the file passed to `-o <file>` (`--output-last-message`), one file per judge.
DON'T wait by grepping a judge's streamed transcript for `VERDICT:`, `tokens used` or any other marker:
a judge that reads an earlier judge's file echoes that verdict into its own transcript.
TEST: every judge verdict in a hand-back traces to a final-message file or `-p` output read after
that judge's process exited. (the fix for three early wake-ups that read a quoted older verdict as the
new one.)
DO state the blocking bar in every code-verdict brief from round 1: BLOCKING is a regression against
the base or a defect in code the change adds with a realistic trigger; behaviour the base already has,
or a case with no realistic trigger, is NON-BLOCKING and goes to a follow-up ticket or the PR's
residual-risk line. A finding that only asks for a guard, cap or limit nobody asked for is dropped, unless it protects access, money, data, or people from a wrong send: that harm cannot be taken back. For money the trigger is realistic when one normal buyer can reach it
(`references/code-best-practices.md` § Build for realistic use); the judge writes those steps down, or the case is NON-BLOCKING. Have the judge label each finding and put only BLOCKING ones on its VERDICT line.
DO stop the fix-and-rejudge loop when the same finding survives two consecutive rounds (§ Judge cadence), and name the
residual in the PR (the same stop rule `/sk:ship-report-and-ensure-correct-user-system-journey` applies to its fix rounds).
TEST: every code-judge brief in the run defines BLOCKING before round 1, and no PR runs a third round
on a repeated finding. (the fix for a monitor hotfix that took 7 judge rounds: rounds 4-7 escalated to
pre-existing and pathological cases until the bar was added at round 6.)
DO open a judge loop on a heuristic over open-ended input (names, addresses, free text, parsing) with
one enumeration pass: the round-1 brief asks each judge to list every input shape in one answer and
classify each as right, safe miss (falls back to the base behaviour) or wrong.
DO fix every wrong shape a rule can tell apart, as a class, and write each shape no rule can decide
(a first name with no surname, a business name read as a person) into every later brief as a recorded
residual decision; later rounds judge only the fixes and regressions.
DON'T mark a later round's new rare shape of a recorded class BLOCKING; it joins the residual list.
TEST: after round 1 no brief lacks the residual list, and no round blocks on a new rare shape of a
recorded class. (the fix for a name parser that took ten judge rounds, one rare input per round.)
DO have each judge state, per decision and per source: its call, the evidence row or link it rests
on, and the best-practice or most widely adopted approach, verified from the vendor's or standard's
own page (§ Source order). Then reconcile: give every judge the others' positions once, settle each
disagreement against the data and the primary source, never by majority alone, and re-query the
source when the judges read it differently.
DO record in the deliverable, per call: each judge's position, the agreed call, and any disagreement
left open with its evidence.
If a judge's subscription, quota or login is unavailable, run the rest, label the call
`one-provider` and name the missing judge; never fall back to an API route.
TEST: every money, access or data call in a hand-back lists two judges besides the author, one per
provider, each with its own position and evidence, or a `one-provider` label naming the missing one.
WHY: a judge from the author's own model family favours the author's reading
([Panickssery et al. 2024](https://arxiv.org/abs/2404.13076)); a panel of judges from different
model families beats one judge and shows less intra-model bias ([Verga et al. 2024](https://arxiv.org/abs/2404.18796)).

## Judge cadence: fix everything, then one round at convergence

DEFAULT: judge a PR once, on the converged head, never after each fix. This is the judge half of
`references/testing-strategy.md` § Verify once, at convergence, which owns the cadence of every heavy check.
DO finish every fix first, checking each with a cheap targeted test or typecheck only (no judge, no
stage skill, no full suite between fixes).
DO run ONE full judge round on that head, both providers' judges in PARALLEL (launch both in the same
step, same sha, same brief) instead of the OpenAI loop first and the Claude judge after.
DO fix ALL findings from that round in ONE batch, then run ONE confirmation pass per provider
limited to the delta (`git diff <judged sha>..HEAD`, brief naming the fixed findings and the BLOCKING
bar). It answers only "are these fixed, and did the fix add a BLOCKING defect".
DO record every surviving non-blocking finding as residual risk in the PR, except code the ask doesn't need: that is taken out. Only a NEW BLOCKING finding
with a realistic trigger earns another delta pass, usually no more than two: stop when a pass would not change what ships, and
hand back with the residuals named.
DO give a small follow-up delta (docs-only, one line, a test-only commit) a delta check by one judge or
by a read of the diff, not a full round; `references/testing-strategy.md` § Follow-up pushes and
waivers carries the stage receipts for it.
DO run the suites, stage receipts and CI once on the final head (that section).
DON'T put "re-judge after every fix until SHIP" in a worker brief: write "fix all findings, then one
delta pass". DON'T re-run a stage skill, a suite or both judges for a small fix.
KEEP: every money, access or data PR and every verdict Simon acts on still gets both providers' verdicts
on the head handed back (§ Independent judges); only the cadence changes.
TEST: a hand-back names its judge rounds and why each was needed, both providers' verdicts
name the handed-back sha, and the full suites ran once on the final head. (the fix for PRs that took 16
and 19 judge rounds, each small fix re-running both judges, every stage and the full suites.)
Sources (mainstream tally, 4 of 4 agree, checked 2026-11): Google Engineering Practices, "Speed of Code
Reviews" (https://google.github.io/eng-practices/review/reviewer/speed.html: several review rounds fit
inside one day, so rounds are cheap only when each is a quick look at the update, not a re-review);
GitHub Docs, "Reviewing proposed changes in a pull request" (comments stay pending and are submitted
as one review); GitHub Docs, "Managing a merge queue" (required checks run on the merge group before
the merge, not per commit); Martin Fowler, "Continuous Integration" (https://martinfowler.com/articles/continuousIntegration.html:
a fast commit build of about ten minutes on each commit, slower secondary suites staged after it).
Google's author-side page states no batching rule, so "fix all in one batch" rests on the GitHub
review model and the staged-build practice; the 2-delta cap is this config's own number.

## Attributing behaviour to an outsider

Simon's words, 2026-12-10: "is it a code fault or an exploitative account or a test account or one of our devs testing or
reviewing?"

DO compare the evidence's own identifiers with our runtime before answering "is this ours?" or
calling traffic, a failure or an account external: the address and network against the CI runner
hosts printed in job logs, provider egress and teammates' machines; the user agent against our test
runners' presets and HTTP clients; the first-seen date against our own merges and provider changes.
DON'T rule out our own systems from a code search. A search finds what the repo names, and a CI
provider's network is named nowhere in it.
DON'T build on the attribution until one identifier matches or every runtime was checked. State what
was checked next to the claim. (the fix for a "scraper" on a hosting network that was our CI's
runners, found only after a block for it failed that same CI.)
TEST: an "external" or "not ours" verdict names the runtime identifiers it was compared against.
DO count the other live sessions on this machine as one of our runtimes when a shared limit or
resource fails (a 429, a lock, a quota, a port): run `ListAgents`, and `SendMessage` each live session
on the same project once to ask whether it used that endpoint or resource in the incident window.
Then fold the answers into the cause and the fix. DON'T wait for a peer to volunteer it.
TEST: a shared-limit diagnosis names which live sessions were asked and what each said. (the fix for
a monitor throttle diagnosed as the monitor alone, while another session's prod reads overlapped
its window.)

## Attributing a defect to a change

DO identify the exact component before naming who or which change caused a reported visible defect:
match EVERY visible string in the screenshot or report to its copy source (the i18n or string table
and each key's call sites, not only a component file whose copy reads the same), and keep only the
component that renders all of them on the reporter's platform.
DON'T name a component found by its title or one code search. Two components can share a title and
most of their copy.
DO then name 2 changes: the one that introduced the behaviour (`git blame` or `git log -L` on the
identified component's deciding lines) and the one that made it reachable for the reporter's
platform, build or cohort (a route, flag, arm or release that started showing it). Write "same
change" when they are one.
DO label the evidence the verdict rests on, one of 3: code read only, a failing test, or a
reproduction under `references/testing-strategy.md` § Reproduce a reported bug first.
TEST: an attribution answer cites the copy key or string match that identified the component, names
the introducing and the reachability change, and labels its evidence (the fix for a regression
blamed on a web component with a matching title, while the screen was a native one sharing its copy,
made reachable on the reporter's device by a later change).
DO list other people's open and recently merged PRs and tickets on the same symptom and window
(`gh pr list --search "<symptom words> updated:>=<window start>"`, the incident channel) and read each
one's stated evidence before giving a live incident's root-cause verdict; build on a better read, cite
the PR. TEST: the verdict names each teammate PR found or says none (the fix for a verdict that missed
a teammate's two revert PRs holding a better per-build read).
DO name a change as a metric shift's cause only after a control shows the base code behaves
differently: the old and new code run side by side in one repro or test. A before/after split in
production data dates the shift; it never names its cause.
DON'T hand back "caused by #N" from a rate that moved after #N deployed. Write "time-correlated with
#N, cause unproved" until the control runs.
TEST: every commit named as a metric shift's cause cites a control run where base and head differ
(the fix for a payment failure blamed on a timer change from a 0-of-18 vs 7-of-8 split, whose
pre-change code then failed identically, 16 of 16, in a WebKit repro).

## Read a metric's writer before calling its movement a fault

DO read the code that writes a metric's rows, and that code's merge history (`git log -S '<reason
code>'`, the linked decision record), before calling a rise or drop a fault or deriving a figure
from those rows. Confirm two things: whether the reason code records a designed limit, and what one
row means (one per event, per search, or only the first refusal).
DON'T post a "real rise" verdict, or a count derived from log rows, until both are confirmed.
TEST: every fault verdict on a metric names the writer's file and the commit that introduced its
reason code. (the fix for a refusal "rise" called a fault in a team channel that was a designed
per-search limit, and an unchecked-cell count understated about 25x because the writer logs only
the first refusal.)

## Who benefits if you act on this?

Ask it of every source before repeating what it says. Discount the source in proportion to its stake
in the answer.

**A vendor is the best source on how their product behaves and the worst on whether to use it.** Both
halves matter. Their docs are authoritative for an API shape, a limit, a config key. The same page
recommending their category of product is marketing, and the recommendation is the product.

The tell is that the advice and the business model point the same way. An SEO product's guide to SEO
concludes you need SEO tooling. A vendor's build-vs-buy post concludes buy. A consultancy's maturity
model puts you one tier below where their engagement starts.

**What to do:** a recommendation from a staked source is a candidate, never a conclusion. Corroborate
it against a source with nothing to sell before it enters your answer. If no unstaked source says it,
say that plainly rather than laundering the claim.

Least-staked first, roughly: standards bodies and academic work, then practitioners publishing
independently, then high-adoption projects (their code is evidence even when their README is
marketing), then vendors, then anyone paid per click.

This is SIFT plus lateral reading (Caulfield): stop, investigate the source, find better coverage,
trace the claim. Standard across university library guidance and professional fact-checking, and
itself sold by nobody.

## Forecasting a metered cost

DO size a billable call that sits behind a cache by counting distinct keys per cache-TTL window, from
a source with a timestamp on every call, then multiply out. Report the daily median, p90 and max
next to the monthly total, and name the TTL the count assumed.
DON'T count distinct keys across the whole sample window: a key seen again after the TTL expires is
billed again, so the count comes out low. A store without per-row timestamps can give ratios only,
never volume. (the fix for a plan-tier recommendation sized at about 8,100 calls a month from
distinct keys over two weeks, when a 3-hour cache meant 9,300 to 12,500)
TEST: the estimate names its TTL, its timestamped source and the daily p90, and a daily cap or plan
tier is compared against the p90 day, not the average.

## Proportion

Scale the pass to the decision, not to the task. A one-line fix in familiar code needs a version check
at most. Choosing a library, adopting a pattern, or touching an unfamiliar platform earns real digging.
The pass is never skipped; it is sometimes two minutes.

DO give every proposed change, unprompted, its practice source and a downgrade verdict: in an audit
list, plan option or PR, each item names the primary source that recommends it and states whether it
removes any protection, check or capability (`no downgrade`, or what it gives up and why). TEST: no
proposal item lacks both (the fix for an audit Simon had to ask twice to verify).

DO start a "does X need the same change?" check with the cheapest precondition test (does X have the
feature, setting or path the change acts on) and stop with a one-line verdict when it does not. Measure
X only once the precondition holds. TEST: a no-verdict on another repo or surface cites only the
precondition read (the fix for measuring a sibling repo's CI that had no merge queue to optimise).

## Research before retrying — don't grind on a brick wall

Simon's words, 2026-12-18: "instead of blindly fixing the config to od the research and see if we can stand on the shoulders
of giants".
When something fails and the cause isn't obvious, **search online (WebSearch/WebFetch, official docs,
GitHub issues) BEFORE retrying the same class of fix.** Two failed attempts at the same wall is the
trigger, and often the FIRST step for an unfamiliar library, an opaque error code (`ERR_REQUIRE_ESM`), a
"works in prod but not dev" split, or a module-load failure. Diagnose the ROOT cause (read the failing
package's code and issues, check version compatibility) over piling on workarounds: a pinned version or
one-line fix beats three layers of hacks. No tool access? Say so and ask me to paste the docs/issue.
