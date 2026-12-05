---
name: meta-verify-best-most-popular-approaches-online
description: Verify online the best, most popular approach for one UX or engineering choice and hand back the accurate answer. States the question and its options, builds a comparison table of how the widest-adopted products and the platform owners (Apple HIG, Material, Google and Android docs, NN/g) handle it with a primary source behind every row, counts the majority pattern, tries to refute it with a second independent source, and returns a TLDR with the verdict, the linked table, the recommended option and what would change it, plus a before/after for a visible UI choice. The narrow, repeatable mid-task check; composes /sk:plan-research for the evidence method. Use for "verify online the best most popular approach", "verify online", "what do popular apps do", "is No data the best label", "what's the industry standard for X", "should we hide the goal when its source is off", or "how do apps deep-link to permission settings".
argument-hint: "the choice to check, and the options if known (e.g. 'No data' vs '0' vs a dash for an empty metric)"
---

# Verify online: the best, most popular approach, with a source per row

The failure this prevents: a mid-task UX or engineering call answered from memory or one blog post,
so Simon has to ask "verify online the best, most popular approach" again and again. The output is a
counted, sourced table and one recommended option, then back to the task that raised it.

Compose, never restate:
- `/sk:plan-research` owns the evidence method: fan-out, adversarial verify, ranking, self-improve.
- `references/research.md` owns §§ Source order, Claims about third parties (one platform owner's
  page per target platform), Who benefits if you act on this?, Independent judges and Proportion.
- `rules/engineering-standards.md` § Choose mainstream, widely-adopted tools owns the adoption bar
  and how to cite an adoption signal.
- `references/tldr-report-formats.md` §§ Answer the prompt, Data table and Before/after unit own the
  hand-back shape; `rules/communication.md` owns the before/after screenshot.

## 1 · Frame the choice
DO state in one line: the question, the 2-4 options (the current one included), the decision it feeds
and the target platforms. e.g. "Empty metric label on iOS and Android: 'No data', '0' or a dash?"
DO separate the fact (what do the leaders do) from the decision (what we ship); the fact is yours to
find, the decision is Simon's only when the evidence leaves a real fork.

## 2 · Pick the panel
DO include the platform owner for every target platform: Apple HIG or Apple developer docs for iOS,
Material or Android developers for Android, NN/g for platform-neutral UX research.
DO add the widest-adopted products in the category, chosen by an adoption signal from the owner's own
page (store rank, install count, stated users) and record that signal.
NUMBER: at least 1 owner row per target platform and at least 5 product rows.

## 3 · Build the table
DO give every row a primary source: the product's own help page or docs, the platform owner's page, or
a screenshot you captured yourself this run with its date. A blog, listicle or forum post only finds
candidates; it is never a row.
DO mark a row you cannot source `UNVERIFIED` and leave it out of the count.
DO keep the terminal table to the § Data table limits (at most 5 columns, short cells), with the
evidence links numbered under it.

## 4 · Count the majority
DO count verified rows per option ("6 of 8 show 'No data'") and name the majority pattern.
DO treat the target platform owner's guidance as the tiebreaker: when it conflicts with the product
majority, say so and recommend the owner's pattern unless the evidence says it is outdated.

## 5 · Try to refute it
DO search for counter-examples to the majority: a leader that does otherwise, an owner page that
contradicts it, an accessibility requirement it breaks.
DO require a second independent source for the verdict: two vendors, or one owner and one product.
DO apply `research.md` § Independent judges to the verdict; it sets when judges run and how many.
TEST: no verdict rests on fewer than 2 independent verified rows, and every counted row has a primary
link.

## 6 · Hand back, then return to the task
DO hand back, in order: the verdict in one line (a check ask ends with `Yay: …` or `Nay: …`), the
table with numbered links, the recommended option, what evidence would change it, and the
`UNVERIFIED` rows.
DO show a visible UI choice as a before/after screenshot in the same reply; fast path
`/sk:work-ask-reply-in-full-before-after-artifact`.
DO resume the task that raised the question and apply the recommended option when it is inside that
task's authorized scope; put a real fork in the one end block.

## Scale to the choice
DO run the full `/sk:plan-research` fan-out when the panel needs more than one pass to source, or
the choice is new to the platform. A choice the owner settles on one page still gets the table, at
the panel minimum above.
