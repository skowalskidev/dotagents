---
name: plan-corroborated-data-verdict-ltv-cac-revenue-per-user
description: Turn a business question ("should we revert X", "which A/B tests to keep or delete", "should we turn on Y", "reply with a data driven decision") into one corroborated, double-checked verdict in the KPI frame. Per arm and platform, same days, team and test devices out, it reports revenue per user dealt, revenue per paying customer, first-year LTV, CAC from real spend, LTV to CAC, with significance, denominators and "too small" when it is. Corroborates every load-bearing number through every connector route, Supabase Vault ones included, re-derives each headline cell a second way, compares a restarted test with its stored prior apples to apples, checks every arm still renders its concept, and records each verdict to score it against the later real outcome. Use for "corroborate the data", "check thoroughly and double check", "data driven decision", "ltv to cac and rev per user", "look at all ab tests, keep or delete", "why are we losing money", or "should we revert the price".
argument-hint: "[the question, the test or switch, and who asked; default: every live A/B test]"
---

# Corroborated data verdict: one deciding number in the KPI frame

The failure this prevents: a verdict read off one table (paid % alone, all-time pooled, one platform,
the database checked against itself), so Simon has to ask again to "corroborate", "double check" and
"look at LTV to CAC and revenue per user". Run all of it on the first ask.

**LTV:CAC decides; revenue per user leads beside it.** This skill is the one home of that rule
(`rules/process.md` and `work-investigate-and-fix` point here). It covers every business, product, ads,
A/B, price, revert and regression verdict, and every revenue or conversion analysis a brief asks for.
DO put first in the table and the reply, per arm, platform and window: LTV:CAC (first-year LTV over
real CAC from all paid channels), revenue per user dealt and revenue per paying customer, each
re-derived a second way. Conversion %, step p-values and funnel splits follow as supporting rows.
TEST: `judge` prints a `lead` block per platform and holds any case whose dealt arm lacks revenue or
real CAC (the fix for a revert recommended on paywall conversion % and p-values with no LTV:CAC).

Compose, never restate:
- `rules/connectors.md` and `references/connectors-setup.md` § Hybrid secrets own the routes (local
  keys and Supabase Vault pointers through `connector_registry.py run`) and the record step.
- `/sk:ship-verify-with-prod-data` owns the read-only production read, cohort coverage and date stamps.
- `/sk:work-does-this-make-sense-to-build` owns the premise check; `/sk:meta-verify-best-most-popular-approaches-online`
  owns the method when the question is a practice rather than a number.
- `references/research.md` §§ Verify before answering, Independent judges, Read a metric's writer
  before calling its movement a fault.
- `bin/kpi_verdict.py` owns the statistics, the rule table, the double check and the verdict ledger.
- The project's own memory owns its recipes: before reading, grep its memory directory for
  corroborate, same days, team devices, day stamps, one bucket and attribution, and apply each hit.

## 1 · Frame the question and check its premise
DO state in one line: the decision (keep / lock in / delete / revert / turn on), the test or switch,
the platforms, the window and who asked. Read the asker's whole thread first.
DO read production before believing any status: the switch row, its change history and recent deals.
A code comment, a registry status or a teammate's report is a claim (e.g. a test "off" that dealt
in the last hour; a test "running" that dealt nobody because its host arm went to 100%).
DO check that every arm still renders its concept when the test was restarted or a redesign touched
its screen: screenshot each arm at phone width and name the distinguishing element (e.g. the dismiss
link in the link arm). An arm missing its element tests nothing; report it before any number.
DO cap any spend projection at the sum of active daily budgets (every live ad set and campaign
budget), never a straight line from morning spend: `kpi_verdict.py budget` with `pace` prints the
budget sum, the straight line and the capped projection (1.75x is the one-day overdelivery ceiling,
not a forecast) (the fix for "on pace for ~$3k" against a $2,659 budget sum).
DO split a claim that names a step ("the pay step, not the ads", "the gift halved") by every funnel
step for the SAME hours of day before agreeing or disagreeing, with `kpi_verdict.py steps`: it names
the first step that moved and whether the claimed one is it, and holds a partial day read without a
same-hours window (the fix for nearly echoing a teammate's pay-step claim as a gift-step finding when
the first-price start was the step that moved).
DO test a premise stated as a fact about the money ("first day we were down", "revenue dropped since
the deploy") against the daily table before building on it, and open the reply with the correction
when it is false (e.g. three earlier losing days in the same fortnight).

DON'T invent a number for something that isn't built. Name the number it's meant to move and the date we read it.
TEST: 100% of business decisions carry both numbers, or say why they can't be measured yet.

## 1b · A loss or a regression rather than a test
DO answer "why did we lose money on day X" with `kpi_verdict.py decompose <case.json>`: per day new
sales, renewals, app-store revenue, disputes and real ad spend; a baseline of at least 14 days; per
platform first-flow viewers, buyers and revenue. It splits the swing into spend, renewals, store,
disputes, new sales per platform (traffic, conversion, price) and sales outside the first flow, checks
the parts sum to the swing, and lists every losing day. Carve a traced cause out of its component as a
`named` part (e.g. one offer step's lost sales inside a platform's conversion).
DO pass `ratio_days` (per platform, per day cash and spend from the payment ledger, upgrades in) so
`decompose` prints cash per $ of spend over the last 7 days beside the target days and each day; state
both in the reply (e.g. iPhone 1.23x over 7 days, 1.08x for the last 3, 0.78x yesterday): an average
alone hides the trend and a payer trend alone hides the cash.
DO judge a suspected merge or switch regression as a `judge` case: control = the window before the
change, challenger = the window after, dealt = the people who reached the step that changed.
DO split each platform's buyers by price tier (full year, month, offer or gift) and by funnel step
(paywall, pay tap, second offer) before saying "no regression": a flat platform total hides a halved
offer step (the fix for a "no flow regression" read that missed an offer step down 60% on one platform).
TEST: the reply's dollar parts sum to the swing, each regression claim names its step, denominator and
p, and every change in the window has a verdict.

## 2 · Build the KPI table
DO compute, per arm and per platform, from one query with one bucket definition:
dealt, buyers, paid %, revenue per user dealt, revenue per paying customer, first-year LTV per buyer
and per dealt (state the renewal assumption and its source), CAC from the real ad spend of the same
platform and days (never synthesized; name a missing spend source), and LTV to CAC.
DO use only days every arm ran, attribute a buyer to the platform of first touch, and count net of
refunds and disputes. Re-price to one list only when price is NOT the variable under test (prices that
moved by day under a copy or layout test); a price test keeps actual receipts.
DO exclude team and test devices, scripted or synthetic traffic and test accounts; print each
exclusion and its count in the table caption.
DO test the deciding KPI itself whenever revenue per payer differs between arms: give each arm its
per-buyer `amounts` (the engine runs a permutation test on per-user first-year LTV), or pass `ltv_p`
or `rev_p` from a per-user test in the query; the verdict's direction follows the KPI that p tested.
When arms carry their own CAC, pass `ltv_cac_p` from a per-user test of LTV:CAC. Conversion alone
never decides a price, offer or cost change, and `judge` holds the verdict without the right test.
DO take each test's horizon and inconclusive default from its registry entry, never from judgement.
DO give the case `"sources": {"<capability>": "read" or why not}` for every connector that could know the numbers, at least two
read, and each arm that dealt `"seen": "<its phone-width screenshot>"`; `judge` holds a verdict without them.
DO write the case to a JSON file and run `python3 ~/.agents/bin/kpi_verdict.py judge <case.json>`:
it prints Fisher p, the Newcombe 95% CI, the sample each arm still needs, and the rule-table verdict
per platform. Several arms against one control set `comparisons` (Bonferroni).
TEST: every row names its denominator, and a read with p at or above the cutoff says "too small" with
the sample it needs, or, for a pay feature, says "lean, not significant"; a lean is labelled a lean.

## 3 · Corroborate every load-bearing number
DO resolve every relevant route (`connector_registry.py resolve` for the database read, payments,
app-store revenue and ad spend) and read each one; record every outcome with `record`.
DO compare each source with the database for the same window: charges, refunds and disputes against
the ledger, app-store transactions against its rows, ad spend daily against the spend snapshot.
Report each as MATCH or MISMATCH with both numbers; never the database against itself.
DO read the payment provider's open disputes with their response due dates in the same pass, and list
the count, the amount and those due within 3 days: an unanswered dispute is lost money the revenue
table never shows.
DO compute per-ad money from the payment ledger with `kpi_verdict.py per_ad`: buyers = ledger new
sales, upgrades counted as dollars, net of refunds and disputes; last touch (the ledger's ad tag at
payment) with first touch (the attribution audit's acquired ad) beside it, the rule named; spend from
the ad platform for the ad's whole life since launch AND the recent window, side by side; the ad
platform's reported value beside ours. Funnel enrollment rows give denominators only: they drop a
payer who paid inside the app and every upgrade, and the engine refuses them as a buyer source (the fix
for a STOP on an ad at 3 of 24 enrollment buyers and 0.63 that the ledger read as 7 buyers plus 2
upgrades, 1.16x since launch). State the tag coverage where tags are partial (e.g. app installs) and
print the scaled ratio beside the tagged one; a platform with no tags reads on the ad platform's value
and says so.
DO read a budget jump from the ad platform's budget-edit activity log (old and new value, time) with
`kpi_verdict.py budget`, never from delivered spend: learning resets follow budget edits, and delivery
may run up to 75% over a daily budget on one day (the fix for "+57% in one day" on four +20% edits).
Name every source with no route (e.g. an ad network with no connector) instead of leaving it out
silently.
DO re-derive each headline cell a second, independent way (another table, the provider, simpler
exclusions) and put it in the arm's `second` block, or the provider's whole-test total in
`second_total`; `judge` names every mismatch and prints `hold` while a cell lacks one or a mismatch is
unexplained. DO close the gap, or put the traced cause in that block's `explained`, before handing
back; a held verdict goes out only as provisional, with each open mismatch named.

## 4 · Compare with the prior
DO run `kpi_verdict.py compare <case.json>` when the test ran before: same metric definitions, same
exclusions, side by side, reported as confirms / contradicts / too small. Align the definitions first
when it prints `apples_to_apples: NO`.

## 5 · Decide and act within the standing rules
DO give one verdict per platform, decided on LTV:CAC, with that number and what would change it. A platform
split is the default whenever the platforms disagree (e.g. revert the losing price on web while the
iPhone read is still too small).
DO apply Simon's standing rules: pay and upgrade features ship on for everyone unless the data says
they hurt; a lock-in deletes the switch, the losing arm and its dead code in the same change; a
production write (a switch value) needs his word or the asker's recorded answer; a reply as Simon goes
only where he said, in the thread he named, shaped by `rules/communication.md` (line 1 the verdict,
then one fact per bullet) and checked by `bin/outbound_message.py`.
DO answer the goal behind the question as well as the question (e.g. "turn on the email field so
buyers get receipts": keep the field off on the data, and fix receipts another way).
DO own the reply once sent: `references/planning-and-tracking.md` § Reply watches.
DO post a re-check of a verdict already sent only when the recommendation changes: run `compare`
against the recorded prior and update the thread only for a platform it prints `contradicts`, or a
LTV:CAC that crossed 1.0. Same call with refreshed numbers: record it, send nothing.

## 6 · Record, then learn from the outcome
DO run `kpi_verdict.py record <case.json>` for every verdict handed back; it stores the window,
definitions and the date its real outcome can be read.
DO score each verdict once its outcome is readable: `kpi_verdict.py due` lists them, `outcome <id>
confirmed|contradicted|too-small --quote '<later reading>'` records it. The end-of-session learning
reads `score`; a contradicted verdict is a lesson for this skill through `/sk:agent-config-update`.
DO show both numbers with every business pick, also when this skill was never called: `kpi_verdict.py replies --root <project>` counts
them once a night (`KPIS.md` 7). Nothing built yet: name the number it should move, the nearest real evidence and the date it is read.
TEST: the hand-back carries the KPI table, one MATCH/MISMATCH line per source, the second derivation,
the prior comparison when one exists, the verdict per platform with its deciding number, and the
ledger id.
