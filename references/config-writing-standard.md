# How every line of this config is written

The one standard for `rules/*.md`, `references/*.md`, every `SKILL.md`, and the `mission` and
`criteria` fields in `contracts/config_contracts.py`.

Read it before writing or editing any of them. `hooks/config-contract.test.py` enforces the
mechanical half; the rest is on you.

WHY: a rule nobody polices is a suggestion, so the mechanical half is tested.

## The shape of every instruction

**DO write the instruction as a DO line.** Open with an imperative verb. Name the real thing — the
command, the flag, the file, the number.
**DON'T write a description of a situation and leave the reader to infer the action.** A line the
reader finishes by thinking "ok" has failed, however true it is.

**DO add a DON'T line whenever the wrong behaviour is the tempting default** — the thing Claude
would reach for unprompted. Name the specific wrong move, not a category.
**DON'T pad every DO with a mirror-image DON'T.** A prohibition against something nobody would do
spends the reader's attention and dilutes the ones that matter.

**DO give the WHY in one clause, on its own line, when the reason changes how the rule is applied at
the edges.** [Anthropic's prompt-engineering guidance](https://claude.com/blog/best-practices-for-prompt-engineering):
explaining why a constraint exists lets the model make better calls on adjacent cases.
**DON'T write a paragraph of rationale, and don't retell the incident that produced the rule in your own words.** One
clause, or a bracketed `(the fix for X)` tag. Simon's raw words are no retelling: they stand beside the rule
(§ Simon's raw words stand beside the rule).
**DO give a specific example beside the general rule, on its own `EXAMPLE:` line.** The rule says what always holds; the
example shows what it looks like once.

The TARGET-type rule mentioned in the moved example remains in `/sk:agent-config-update` § Step 4 · Generalize — the core craft.

- **Keep ONE concrete example, framed as illustrative — and for a cross-project target (a skill or the
  global CLAUDE.md) keep the EXAMPLE itself generic.** Retain a real instance so the rule is actionable,
  marked as an example ("e.g. …", "the fix for X"), never as the whole scope — Simon's house style is a
  generic rule plus a concrete "the fix for …" tag. The example must be a GENERIC category or mechanism,
  NOT a specific one-off product, project, client, or brand name that anchors a universal rule to a single
  case (e.g. write "right after connecting an external billing provider", NOT "right after connecting
  RevenueCat"). If the only instance you have is brand/project-specific, abstract it up to its category so
  the rule reads as applying to ANY scenario, project, or case. (A project `CLAUDE.md` is the exception —
  per the TARGET-type rule below, concrete project nouns belong there.) Don't strip the example (too
  abstract to act on) and don't let it overfit to one case.

## Keep the existing words and add to them

Simon, 2026-12-23: "don't water down the config but it should be allowed to be changed when necessairy, otherwise add new text
to the existing text and reword only if the change ie rewording is needed but default to building on top of it to prevent
regresssions". And: "once again keep original verbatim and add to it".

**DO keep every existing line of a rule, reference, skill or goal word for word and add the new text to it.** That is the
default for every change, a repair and a simplification included.
**DO change or remove a line only when it is `wrong`, `contradicts` something newer from Simon, or is `repeated`,** and show it
in the commit body, one line each:
`Reworded: <file> | wrong|contradicts|repeated: <why> | "<old>" -> "<new, or removed>"`
**DON'T shorten a line to save room or to sound better.** Make room by moving a line, unchanged, to the reference its rule
points at. A line that comes back word for word in the same change was moved and needs no reason.
**DON'T soften or summarise Simon's own words.** A summary stands beside them, never in their place.
**DO write the specific example together with the general advice.** One without the other is a watered-down line.
WHY: "keep looping till it is" had become "is checked against the result"; the loop was gone and nobody noticed.
TEST: 0 removed or reworded lines without a named reason, read from the diff of the whole change.

**DO show Simon a change to a rule, KPI, reference or skill as two full texts side by side: the old text word for word and
the new text in full,** each line of what is added included.
**DON'T show it as a summary column, a "do / don't" digest or "in short".** Too long for the chat: show the changed lines in
full and link the file, never a shorter wording of them.
Simon, 2026-12-23, after the third time: "So keep the words. From before the changes and then just add the new stuff".
EXAMPLE: a table headed "Yesterday's text, unchanged | Added below it (in short)" gave each goal's new lines as one phrase.
The next one, "Before, word for word | Added, in full", showed them.
TEST: every cell under "old" or "new" stands word for word in the old or the new file.

DON'T delete or trim an existing instruction, example or TEST to fit:
  that silently weakens a rule nobody asked to change.
Here, “to fit” means to fit the `rules/` byte budget.

TEST: each line removed from `rules/` reappears in a reference the rule
  points at (the fix for a draft that cut existing examples from a rule file to fit a new section).

DO keep existing examples word for word too.
DON'T shorten Simon’s own words.
The landing check reads the removed lines and refuses the change.

## Simon's raw words stand beside the rule

Simon, 2026-12-24: "in the config as it updates and It should follow this format. So it contains the language, like the do's,
don't, the tests, the examples, et cetera, and the raw words that I have so that the whole convig works in this framework."

**DO write every new or changed rule in this order:** the rule, `Simon's words:` with the date, DO, DON'T, EXAMPLE, TEST, then the pointer to the full rule.
**DO copy his words exactly, typing mistakes included, from the message he typed or spoke.** DON'T quote from a summary or from memory, and DON'T invent a quote: a rule that came from evidence names that evidence instead.
**DO use text only.** Describe in words what matters in a picture, video, sound or file he points at. DON'T commit the picture, video or sound.
**DO replace each sensitive part with a generic word in square brackets, even when he said it himself,** and keep every other word: names of people, products, projects, customers and accounts, amounts, links, unreleased plans, anything secret.
**DO have the security check read every quote before it lands:** the scan refuses known private names and secrets, and a second reader looks for what a scan can't know. In doubt, make it generic.
**DO keep the quote in the reference file that holds the full rule** when the short rule sits in `rules/`, because those files load in every session and are full.
**DO name the origin of every new or changed DO / DON'T line in the commit that writes it,** one line per file:
`Simon's words, <date>, for <file>: "<what he typed>"`, or `Source: <file>: <research page, measured defect, or the existing
rule it repeats>` when it did not come from him. A dated quote added beside the rule counts too.
**DON'T write "his order" as a source.** Quote him.
EXAMPLE: he sends a picture and says a button is in the wrong place. The rule holds his sentence and `[picture: the button sits in the middle of the screen, the other screens have it at the top]`, not the picture.
TEST: rules that came from him without his words = 0; sensitive details in a quote = 0; pictures, videos or sounds added = 0.
TEST: DO / DON'T lines landed with neither his dated words nor a source = 0.
Checked at landing by `bin/config_text.py` (`quote_problems`): `privateNames` in `identity.local.json` holds the known names.
The origin is checked by `bin/config-land-check.py` (`rule_words_missing`): a moved or reverted line is not new, and a changed
line keeps the words that already stand in its section.

## Reference a config part; never re-explain it

Simon's words, 2026-12-23: "refactor the parts which it repeats from the config, and then reference it".

The config is abstraction: every skill, `references/*.md` catalog and hook states its own purpose ONCE,
in its own file. A description of it written anywhere else is a copy that drifts when the original changes.

**DO name a part you compose and stop** — `/sk:work-superspeed`, `references/parallelization.md` — with
no gloss on what it does. Its own `description` or opening line already says that.
**DON'T add a parenthetical or clause re-explaining it** — "`/sk:work-superspeed` (fans work across
sessions)" is the drift surface: the skill's real description moves and the copy lies. The precedent to
copy is `work-copilot-agile-build`'s "Drives X and Y; does not re-explain them".
**DON'T add a pointer the SAME file already carries.** Before naming a sibling skill or catalog, search
the file — if it is already referenced, the addition is pure duplication (e.g. the paragraph that named
isolate-environment, superspeed and end-report when all three were already pointed to elsewhere in the file).
TEST: every part a config file names appears WITHOUT a description of its behaviour, and appears once in
that file.

- **DO extract a mechanic a NEW skill shares with an existing part into ONE SSOT, and point both at it.**
  When the new skill reuses a sibling's plumbing (a git ritual, a poll loop, a handoff shape), move that
  mechanic into the `references/*.md` catalog that owns the domain, trim the sibling to a pointer, and have
  the new skill compose the same section — a legitimate cross-file refactor, not scope-creep.

The following example was moved unchanged from `references/code-best-practices.md` § Single source of truth. “This file” names that source.

Here, “that rule” means the single-source rule.

This file used to carry its own copy of that rule, and by
2026-08-03 the copy had silently lost two of the owner's bullets — "share BEHAVIOUR, not just values"
and "a new guard belongs on every path that needs it". Anyone reading the copy got a weaker rule than
the one Simon wrote, which is precisely the failure the rule predicts.

TEST: the new skill names no sibling's step by number, and any mechanic two parts share
  appears in exactly one file.

`hooks/config-contract.test.py`
now fails on a paragraph that appears in two config files.

DO apply this standard to `KPIS.md` and `CLAUDE.md` too.
DO keep the full rule in one place, and point to it from every other place that needs it.
DON'T copy a rule into a second place, or leave a shorter copy that passes for the whole rule.
TEST: rules written out in full in two places = 0; pointers to a section that doesn't exist = 0; information lost in a move = 0.

## The three things a rule must state

**DO state all three, in this order: the DEFAULT to apply, the NUMBER or threshold, the TEST that
catches a violation.**
**DON'T ship a rule missing the TEST.** If you cannot name what a violation looks like, you have not
found the rule yet — you have found the topic.

These qualify:
- "Cut the number of text sections to the minimum a human can scan-read. Count them before and after;
  if the count didn't drop, you compressed instead of deleting."
- "Default to a label only: 2-5 words, no verb. A sentence needs a reason to exist."
- "Every section a human reads is TL;DR-first and actionable. Assume they read the first line only."

These do not, and are the exact drivel this standard exists to stop:
- "Prefer less text." — no default, no number, no test.
- "Consider whether the section is needed." — a question. Claude answers yes and changes nothing.
- "Ask what decision the user makes from this block." — instructs a deliberation, not an act.
- "Be careful with X." — names a feeling.

## Banned words, because each one hides the missing number

**DON'T use: should, consider, try to, where possible, as appropriate, be careful, be mindful,
generally, typically, ideally, aim to, prefer (without a number), make sure to think about.**
**DO replace each with the number or the imperative it is standing in for.** "Prefer shorter" becomes
"at most 40 words". "Be careful with X" becomes "DO X. DON'T Y."

`config-contract.test.py` fails any `mission` or `criteria` string containing one of these.

## Missions

**DO write each `mission` as the OUTCOME the part produces, in one sentence, naming who benefits and
what changes for them.**
**DON'T restate what the part IS — that is `purpose`, and it already exists one field above.**
TEST: read a proposed diff against the mission and say "this serves it" or "this trades against it".
A mission that cannot decide that is not a mission.

- Qualifies: "A task that genuinely divides finishes sooner AND correct, with Simon uninvolved
  between dispatch and the gate."
- Fails: "Runs slices in parallel efficiently." — describes the mechanism, decides nothing.

**DO rank any proposed change against the mission FIRST and the local metric second.**
**DON'T report a change that improves a local metric while working against the mission as an
improvement.** Report it as a TRADE-OFF, labelled, for Simon to decide.

## Length

**DO delete a whole section before shortening it.** Count the sections before and after; if the count
did not drop, you compressed.
This is about text you are drafting, never about text already in the config: that stays word for word
(§ Keep the existing words and add to them; `KPIS.md` 8).
**DON'T let any single criterion run past 40 words.** Past that it is a paragraph wearing a bullet.

## Policing, so this cannot rot

Simon's words, 2026-12-23: "or should we just merge all and do all the tests etc once to really speed things up and add this
to the config to be the default?"

**DO let `bin/config-land-check.py` run the full suite once, after the complete config edit batch and
review fixes converge** (`skills/sk/skills/agent-config-update/SKILL.md` § Step 6b). Apply `testing-strategy.md` § Defects first to evidence reuse and
failure reruns. TEST: edits within one authorized batch do not each trigger a contract-suite run.
**DON'T narrow a check to make a line pass.** A failure means the line is wrong. Widen the check only
when it fires on text that genuinely qualifies — a guard that cries wolf gets switched off, so a
false positive is a defect in the check.

**DO apply this standard to config edits made through `/sk:agent-config-update`, which is the only
route for them.** Its Step 4 points here rather than restating it.
