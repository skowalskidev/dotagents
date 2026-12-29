#!/usr/bin/env python3
"""Check a fetched PR against the ship harness landing gate; exit non-zero naming each missing row.

  pr-landing-gate.py --repo <owner/name> --pr <n> [--body FILE]

With --body the text in FILE is checked as if it were posted: write the text, check it, then post it once. That run records nothing.

Fetches the PR body markdown and body_html (`gh api ... full+json`) and every review thread (gh
GraphQL), then checks the rows /sk:ship-full-detailed-workflow § Landing gate lists. SECTIONS below
is the ONE home of the PR body's section headings: /sk:ship-pr, references/tldr-report-formats.md
and the harness name this file instead of restating them. A heading matches with any emoji or
punctuation prefix and any case ("## 🚀 Deploy TLDR"), and may carry a suffix after a non-letter
("## Test matrix (head abc1234)"). The Test matrix heading names the PR's current head sha, so a body
written for an earlier head fails (/sk:ship-pr § Rewrite the body when the PR changes). The TLDR table
header names Before, After and Why, in that order. The Test matrix section also holds a Real-environment
walk line. On a deep PR whose changed files touch native app code (ios/ or android/, tests excluded) or a
payment or entitlement path (PAYMENT_PATH), that line names a simulator, device or local-stack walk with
PASS, or a reasoned does-not-apply naming why no user journey changed; a line resting on unit tests, or a
does-not-apply giving any other reason (e.g. "a real purchase cannot run locally"), fails
(references/testing-strategy.md § Pre-merge end-to-end on a local stack).
On a Standard or Deep PR, the Test matrix table whose rows hold COVERED carries a 'Fails without the
change' column, filled on every COVERED row (`base fails`, `mutant <break>: FAILED` or `n/a: <why>`),
and no cell records a surviving mutant (references/testing-strategy.md § Prove each test fails without
the change).
The Regression check section holds one row per pre-existing file the PR modifies, renames or removes
(the PR's file list, `gh api .../pulls/<n>/files`), each with PASS or INTENDED and a filled cell in the
table's Base-vs-head evidence column: the method is references/testing-strategy.md § Regression check.
At every tier the same section holds the No-regression block: a `No-regression:` line, then `Happy
paths:` and `Paid paths:` (three or more words each) and `Speed and results:`, `Errors:`, `Loading
screens:` and `Blocked steps:`, each PASS, INTENDED or N/A followed by three or more words of evidence.
A PR whose Test matrix names the deep tier holds a Value safety section: its six labelled lines, or a
reasoned does-not-apply (references/testing-strategy.md § Value safety). Unless its Provider lifecycle
line is a reasoned does-not-apply, the section holds a Provider lifecycle sub-heading whose table has
one row per documented provider case (PROVIDER_CASES minimum), each with a doc link and a SAFE, GAP or
N/A verdict, and no GAP row.
A Screenshots or Verification runs section that posts no evidence and states no visible surface (or a
does-not-apply) carries a "Checked outputs:" clause naming what was compared on base and head
(references/screenshot-review.md § Visible surfaces); a bare "No eligible frontend surface" fails, and so
does a reason naming "no new screen", "no new copy", "existing screen", "existing step" or "same screen".
In a repo that ships a native app (a top-level ios/ or android/ directory), a PR that changes any other
runtime file (a server, database, Worker or hosted web file the installed builds call or load) holds,
in Deploy safety, the installed-version table, one `Old build <version> against the new backend: PASS`
line per walked version or an `Installed builds: not reached, <why>` line, and a `Waits for the new
build:` line (references/git-pr-deploy.md § Deploy safety check 4). While no changed file defines a
contract old builds call (a bridge, server route or function, database schema or migration), an `Installed
builds: code read, no ... contract ...; batched ...` line replaces those rows. An `Old build ... BLOCKED` line is
recorded but fails the gate: an unwalked installed build is never a pass. A file matching the project
entry's `installedBuilds.pathsIgnore` globs in the local connector overlay (read through
bin/monitoring_only.py, e.g. a separate marketing-site Worker the app never loads) reaches no installed
build; an unreadable overlay ignores nothing.
A PR that changes a backfill, replay, reprocess, resync, reindex or bulk-import route (LONG_RUN_PATH, tests
excluded), at any tier, holds a `Platform limit:` line (references/git-pr-deploy.md § Deploy safety check 5):
a measured or estimated run time at production volume against the platform's limit (two durations), or
chunking (since/until, cursor, window or batch) with a bounded concurrency number, or a reasoned
does-not-apply. A missing or bare line fails.
In such a repo every Standard or Deep PR's Deploy TLDR, a native-only or web-only PR included, holds an
app build line: `No app build needed: <why>` or `Needs an app build: <which parts wait for it>` (check 4).
A Light PR (the Test matrix's first named tier is light, no deep tier is named, and no changed file is
native app code or a payment or entitlement path) needs fewer rows, because references/testing-strategy.md
§ Size the checks to the change skips those stages at Light: no Prod data or Deploy safety heading, no
Base-vs-head column in the Regression check table (each modified file still has its PASS or INTENDED
row), no Real-environment walk line, and the app build line only when the diff reaches installed builds.
When it does, the installed-build rows above still apply, and the `Installed builds: not reached, <why>`
line alone passes: no version table or Waits line. A Light Screenshots section that posts images posts
the BEFORE/AFTER pair, two images or more: with the PR open, it stands in for the
sk:ship-screenshot-changes stage receipt (hooks/intent-ledger.sh).
A Hotfix PR (the Test matrix's first named tier is hotfix and it names no deep tier) is sized by
references/testing-strategy.md § Hotfix tier: it fails when its changed files hold more than
HOTFIX_MAX_FILES product file (tests, docs and CI excluded) or any migration, schema or SQL file. Its
Test matrix holds the Root cause, Mainstream practice (a link, or departs: <why>) and Judge lines and
the Fails without the change column; its Regression check holds the Base-vs-head column and the
No-regression block; its Deploy TLDR holds Check:, Smoke: and Rollback:. It needs no Prod data
heading, no merge-train or rollback row and no Part verdicts. The safety rows stay when the diff touches
them: a payment, entitlement or auth file (VALUE_PATH) needs Value safety, native app code or a payment
path needs the Real-environment walk, and a file installed builds load needs the installed-build lines.
Prod data, Value safety, Deploy safety, Price match, Regression check, Parity and the Security line of Review
never pass on their own FAIL, BLOCKED or not verified as the last verdict of a row or line (check_own_verdicts): that is a seen failure, closed only by
a repair and a PASS in the same section, on this or a carried head.
`--feedback-count` prints the PR's reviews, review comments and non-bot comments, so the gate can tell
a Light or Hotfix PR with nothing to resolve (hooks/intent-ledger.sh light_waivers).
A posted Part verdicts section holds a table whose header names Verdict, Mainstream practice, Regression
evidence and a judge column per provider, with a primary-source link in every row
(references/tldr-report-formats.md § Part verdicts). The section is checked when present, so a PR body
written before it existed still passes; the work harness's TEST requires it on Standard and Deep build,
adopt and rebuild PRs. A Light PR's Part verdicts section is never checked: its judges are not required
(references/research.md § Independent judges).
A Standard or Deep PR holds a Reuse section: one | Component | Upstream | Source | Verdict | row per
component the diff implements, an https owner doc per row, Verdict reuse, extend, replace or custom, and
each custom row reading `nothing upstream does <X>` (references/code-best-practices.md § Reuse table;
hooks/mainstream-first-guard.py reuse_errors is the one parser, shared with bin/kpi.py reuse).
A PR whose title or --brief text (the ticket or brief) names a port, counterpart or "same as" another app,
platform or flow (PORT_CLAIM) holds a Parity section: a | State | Source | Port | Test | Verdict | table, one
row per source state, each with a test and MATCH or CANT, and one '### Can't match, why' line with a policy
link per CANT row (references/planning-and-tracking.md § Port parity). A posted Parity section is checked
whatever the title says.
Every posted image renders: body_html holds at least one <img> per image the body references (a Markdown
image with alt text, or an <img> tag, outside code). An <img> whose alt holds a raw double quote ends the
attribute early, so GitHub shows the whole tag as text (references/screenshot-review.md § PR evidence
template; `bin/pr-evidence.py size-images` writes the tags with the alt escaped).

A PR built from a supplied design holds a Design match section (references/workflow-loops.md § Build
from a supplied design source): it is required when `--design-board` names a board (intent-ledger.sh
passes one per `board:` line of the session's design note) or the body says it implements a design
(DESIGN_CLAIM), and checked whenever present. Its heading names the PR's head sha; its table has one row
per board and state with Board, Report, Failed, Missing, Extra, Unmeasured and Verdict columns, every
row PASS with 0 in each count and a .report.md path, every named board in a row; each exception line
names its `cause:` from DESIGN_CAUSES. A reasoned does-not-apply passes only when no board was named.

A PR that changes price, offer, paywall or upgrade (money_change, read from the changed files and the diff
text) holds one Money: line (check_money). A PR with a runtime effect names its after-deploy check: a Smoke
line, an acceptance plan or a written 'No smoke:' reason (check_after_deploy). A no-visible-surface line is
checked against the diff (check_surface_claim), and a CI bot's footer image never counts as a picture.
All three bind PRs opened after their landing and are notes for older ones; his merge order covers the two
text lines, and the gate then opens a row to add them after the merge.

A body with media carries one Phones checked: line (check_small_phones), for PRs opened after its landing; his merge order
covers a missing line, never one that names a failing control.

When Simon's merge order for the PR is logged (bin/decision_ledger.py, merge_ordered), the
Verification runs and Screenshots rows are evidence only: each prints as WAIVED and none fails the gate
(evidence_waiver), walked by him or not. A posted scenario that FAILED (failed_scenarios) is a finding, not missing
evidence: it still fails unless he walked the change himself or it has no visible surface. Every other row still fails. The acceptance row ('cite the frozen product plan ID')
prints N/A instead of failing for a PR that cites no plan and either was opened before the plan store
reached production or carries Simon's logged merge order (obligations.product_plan_waiver).
It prints N/A too when no plan was ever made for the PR or its branch (obligations.product_unplanned); a store or
branch that cannot be read fails.

`--rerun-plan <sha>` prints which ship-harness work a merge-ordered PR still owes since the head that
last passed: CARRY (every later commit is catch-up only: run the local gates, affected tests and CI,
re-run no harness stage) or RERUN with the first commit that changed product files.

hooks/intent-ledger.sh `gate <branch> <sha> PASS` runs this for a branch with an open PR and refuses
to record PASS unless it exits 0. Exit 0: one PASS line. Exit 1: one FAIL line per missing row.
Exit 2: usage error, or a fetch failed (a fetch failure never passes).
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from outbound_message import rendered_table_problems
import ship_on  # references/git-pr-deploy.md § Ship live by default
import importlib.util as _ilu

_spec = _ilu.spec_from_file_location("mainstream_first_guard", HERE.parent / "hooks" / "mainstream-first-guard.py")
REUSE = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(REUSE)

# The PR body's section headings, in body order. Key = gate row name, value = canonical heading.
SECTIONS = {
    "TLDR": "TLDR",
    "Deploy TLDR": "Deploy TLDR",
    "Existing accounts": "Existing accounts",
    "User journey": "User journey",
    "System journey": "System journey",
    "Reuse": "Reuse",
    "Test matrix": "Test matrix",
    "Regression check": "Regression check",
    "Prod data": "Prod data",
    "Value safety": "Value safety",
    "Deploy safety": "Deploy safety",
    "Review": "Review",
    "Verification runs": "Verification runs",
    "Screenshots": "Screenshots",
    "Part verdicts": "Part verdicts",
    "Design match": "Design match",
    "Parity": "Parity",
}
# Named for body order and the rewrite; /sk:ship-pr owns when each appears, so the gate checks neither.
LAYOUT_ONLY = ("Existing accounts",)
MATRIX_COUNTS = ("COVERED", "GAP", "NEEDS-DRIVING", "SKIPPED")
# references/workflow-loops.md § Build from a supplied design source: the seven causes an exception may name.
DESIGN_CAUSES = ("data", "gate", "asset", "ours", "depicts product", "phone fit", "agreed")
# What each section must hold, printed with a missing heading so one gate run names every requirement
# instead of revealing them one rewrite at a time. Keep in step with the checks in check_body.
NEEDS = {
    "TLDR": "first heading; a | Change | Before | After | Why | table, biggest impact first; a **Do:** line",
    "Deploy TLDR": ("the next heading after the TLDR; numbered deploy steps; in a repo with a native app, "
                    "a 'No app build needed: <why>' or 'Needs an app build: <which parts wait>' line"),
    "Existing accounts": "when behaviour changes for existing accounts: activation model, interacting settings, who sees it and when",
    "User journey": "what the user goes through",
    "System journey": "what the system does, in steps",
    "Reuse": ("on a standard or deep PR, a | Component | Upstream | Source | Verdict | table, one row per component "
              "the diff implements, an https owner doc in Source, Verdict reuse, extend, replace or custom, and a "
              "custom row reading 'nothing upstream does <X>' (references/code-best-practices.md § Reuse table)"),
    "Test matrix": ("a tier named (hotfix, light, standard or deep) with its trigger; counts for "
                    + ", ".join(MATRIX_COUNTS) + "; a results table; a 'Real-environment walk:' line "
                    "with PASS, a reasoned does-not-apply or a skip line; on a deep PR touching native app "
                    "code or a payment or entitlement path, the simulator, device or local-stack walks with "
                    "PASS, or a does-not-apply naming why no user journey changed; on a standard or deep PR, "
                    "a 'Fails without the change' column filled on every COVERED row, no mutant surviving; "
                    "on a hotfix PR, the Root cause:, Mainstream practice: and Judge: lines"),
    "Regression check": ("a table with a Base-vs-head evidence column; a row per modified pre-existing file, "
                         "each with evidence and PASS or INTENDED; a No-regression: block with Happy paths:, "
                         "Paid paths:, and Speed and results:, Errors:, Loading screens:, Blocked steps: each "
                         "PASS, INTENDED or N/A with evidence"),
    "Prod data": "a PASS or FAIL verdict and a cohort table, or a reasoned does-not-apply; not on a Light PR",
    "Value safety": ("on a deep-tier PR, the lines Happy path:, Failure re-enacted:, Wrong recipient:, "
                     "Incident replay: (with N/N), Provider lifecycle: and Residual risk:, or a reasoned "
                     "does-not-apply; a ### Provider lifecycle table (Case | Provider doc | Verdict | "
                     "Evidence) with a doc link and SAFE, GAP or N/A per row, no GAP, unless the Provider "
                     "lifecycle line is a reasoned does-not-apply"),
    "Deploy safety": ("a merge-train result and a rollback, or a reasoned does-not-apply; in a repo with a "
                      "native app, when the PR changes a file its installed builds call or load: a version "
                      "| share table, 'Old build <version> against the new backend: PASS' per version or "
                      "'Installed builds: not reached, <why>', and 'Waits for the new build: <list or none>'; "
                      "a Light PR needs the heading only for those installed-build lines, and then the "
                      "not-reached line alone"),
    "Review": ("the full-diff pass's sha and file count with its CRITICAL/HIGH result, a | Finding | Verdict | "
               "table (FIXED <sha> or KEPT <why>), and one Security: line; canonical completed provider reader "
               "lines naming the current or carried head and SHIP output, without open FIX/FAIL/BLOCKED"),
    "Screenshots": "an image, or a no-visible-surface reason with a 'Checked outputs:' clause",
    "Part verdicts": ("a table whose header names Verdict, Mainstream practice, Regression evidence and "
                      "a judge column per provider; a primary-source link in every row"),
    "Design match": ("'## Design match (head <sha>)'; a | Board | Report | Failed | Missing | Extra | "
                     "Unmeasured | Verdict | table, one PASS row per board and state with 0 in each count and "
                     "its .report.md path; one 'cause: <" + "|".join(DESIGN_CAUSES) + ">' line per exception"),
    "Parity": ("on a PR whose title or brief names a port, counterpart or 'same as X': a | State | Source | "
               "Port | Test | Verdict | table, one row per source state, a test in every row, Verdict MATCH "
               "or CANT, and a '### Can't match, why' line with a policy link per CANT row"),
}


NO_OUTPUTS = ("{}: a no-surface or does-not-apply line with no 'Checked outputs:' clause naming the "
              "outputs compared on base and head (chat replies, messages, bot posts, admin pages)")


def no_heading(row):
    """The missing-heading line for a row, with everything its section must hold."""
    return f"{row}: no {SECTIONS[row]} heading (needs: {NEEDS[row]})"
DOES_NOT_APPLY = re.compile(r"does(?: not|n['’]t) apply|\bN/A\b", re.I)
NO_SURFACE = re.compile(r"no (?:eligible |changed |visible )?(?:frontend |UI |user-facing )?surface|"
                        r"no (?:frontend|UI|visible) change", re.I)
# references/screenshot-review.md § Visible surfaces: a no-surface claim names the outputs it compared.
CHECKED_OUTPUTS = re.compile(r"checked outputs\W{0,3}:\**\s*\S+(?:\s+\S+){2,}", re.I)
# references/screenshot-review.md § Visible surfaces: a change to which existing screen or step a person
# reaches is visible, so "no new screen" or "reuses an existing screen" is never a no-surface reason.
ROUTE_REASON = re.compile(r"no new (?:screens?|copy)\b|\bexisting (?:screens?|steps?)\b|\bsame screens?\b", re.I)
ROUTE_MSG = ("{}: the no-surface reason names a new-screen or new-copy test; a change to which existing screen "
             "or step a person reaches is visible (references/screenshot-review.md § Visible surfaces)")
# references/testing-strategy.md § Size the checks to the change: a Light or Standard PR keeps each
# skipped heading with this line, and its trigger is at least three words.
TIER_SKIP = re.compile(r"Skipped \((?:tier )?(?:hotfix|light|standard)\)\s*:\s*\S+(?:\s+\S+){2,}", re.I)
DEEP_TIER = re.compile(r"\btier\b\W{0,3}deep\b|\bdeep\W{0,3}tier\b", re.I)
LIGHT_TIER = re.compile(r"\btier\b\W{0,3}light\b|\blight\W{0,3}tier\b", re.I)
HOTFIX_TIER = re.compile(r"\btier\b\W{0,3}hotfix\b|\bhotfix\W{0,3}tier\b", re.I)
# references/testing-strategy.md § Hotfix tier: one product file, no migration, schema or SQL file.
HOTFIX_MAX_FILES = 1
MIGRATION_PATH = re.compile(r"(^|/)(migrations?|db|schemas?)/|\.sql$|(^|/)schema\.[a-z]+$|\.prisma$", re.I)
# The lines a Hotfix PR states in place of the stages it skips, each with three or more words after it.
HOTFIX_MATRIX_LINES = ("Root cause", "Mainstream practice", "Judge")
HOTFIX_DEPLOY_LINES = ("Check", "Smoke", "Rollback")
# A hotfix touching auth or access keeps Value safety beside the payment paths.
AUTH_PATH = re.compile(r"auth|login|sign-?in|permission|polic(?:y|ies)", re.I)
# references/testing-strategy.md § Size the checks to the change: one BEFORE/AFTER pair at Light.
LIGHT_PAIR = 2
# references/testing-strategy.md § Value safety: the labelled lines, in order.
VALUE_LABELS = ("Happy path", "Failure re-enacted", "Wrong recipient", "Incident replay", "Provider lifecycle",
                "Residual risk")
# references/testing-strategy.md § Value safety question 5: one matrix row per documented lifecycle category.
PROVIDER_CASES = 11
LIFECYCLE_HEADING = re.compile(r"^#{3,6}\W*provider lifecycle\b", re.I | re.M)
LIFECYCLE_VERDICT = re.compile(r"\b(SAFE|GAPS?|N/A)\b")
TIER_NAMED = re.compile(r"\btier\b\W{0,3}(?:hotfix|light|standard|deep)\b|\b(?:hotfix|light|standard|deep)\W{0,3}tier\b", re.I)
# /sk:test-automated-full-matrix's real-environment walk: one line in the Test matrix section.
WALK = re.compile(r"^.*real[- ]environment walk.*$", re.I | re.M)
# references/testing-strategy.md § Pre-merge end-to-end: a deep PR touching native app code or a payment or
# entitlement path walks its changed journeys on a real client; unit tests and "cannot run locally" never count.
NATIVE_CODE = re.compile(r"^(?:ios|android)/")
NATIVE_TEST = re.compile(r"(?:Tests|androidTest|/test)/|Tests?\.(?:swift|kt|java|m)$")
PAYMENT_PATH = re.compile(r"payment|paywall|payer|checkout|stripe|revenuecat|entitlement|purchase|subscri|"
                          r"billing|refund|invoice|storekit", re.I)
NATIVE_ENV = re.compile(r"\b(?:simulator|emulator|device|iPhone|iPad|TestFlight)\b", re.I)
WALK_ENV = re.compile(NATIVE_ENV.pattern + r"|\blocal stack\b|\bbrowser\b|\bPlaywright\b", re.I)
UNIT_TESTS = re.compile(r"\bunit[- ]tests?\b|\bXCTest\b", re.I)
WALKED = re.compile(r"\bW\d+\b|\bwalk(?:s|ed)\b|\bjourneys?\b|\bend[- ]to[- ]end\b|\be2e\b|\blocal stack\b", re.I)
NO_JOURNEY = re.compile(r"\bno (?:user[- ]|purchase |payment |sign[- ]in |changed )?journeys?\b|"
                        r"\b(?:changes|touches|alters) no (?:user[- ])?journeys?\b|"
                        r"\bjourneys? (?:is |are |stays? |stay )?(?:unchanged|not changed)\b", re.I)
# references/workflow-loops.md § Build from a supplied design source: a body claiming a design build
# owes a Design match section, and each recorded exception names one of the seven allowed causes.
DESIGN_CLAIM = re.compile(r"\bpixel[- ]perfect\b|\b(?:implement|build|built|recreat|replicat|match)\w*\s+"
                          r"(?:(?:the|these|this|our|a|its)\s+)?(?:supplied\s+|approved\s+|new\s+)?"
                          r"(?:designs?|design boards?|boards?|mockups?|figma)\b", re.I)
# references/planning-and-tracking.md § Port parity: a port, counterpart or "same as X" build owes a parity
# table proving the source's behaviour state by state. Read from the title and any --brief text (ticket or
# brief), never the body, whose prose says "same as" loosely.
PLATFORMS = r"(?:ios|iphone|ipad|android|web|mac|macos|windows|desktop|mobile|native)"
TARGET = r"(?:the\s+|our\s+|its\s+)?(?:" + PLATFORMS + r"\b|[\w-]+(?:\s+[\w-]+)?\s+(?:app|flow|screen|page)s?\b)"
PORT_CLAIM = re.compile(r"\bport(?:s|ed|ing)?\s+(?:[\w-]+\s+){0,2}(?:to|from|of)\s+" + TARGET + r"|\bport(?:s|ed|ing)?\s+"
                        + TARGET + r"|\b" + PLATFORMS + r"\W{0,2}port\b|"
                        r"\bcounterparts?\b|\bsame as\s+" + TARGET + r"|"
                        r"\blike the " + PLATFORMS + r"(?: app)?\b|\b(?:1:1|one[- ]to[- ]one) (?:copy|clone|port)\b", re.I)
PARITY_COLUMNS = ("State", "Source", "Port", "Test", "Verdict")
PARITY_MATCH = re.compile(r"^\W*MATCH\W*$", re.I)
PARITY_CANT = re.compile(r"^\W*CAN['’]?T(?: MATCH)?\W*$", re.I)
PARITY_EMPTY = re.compile(r"^\W*(?:|none|n/?a|todo|tbd|missing|no test|-+|—)\W*$", re.I)
CANT_HEADING = re.compile(r"^#{3,6}\W*can['’]?t match\b[^\n]*$", re.I | re.M)
DESIGN_COLUMNS = ("Board", "Report", "Failed", "Missing", "Extra", "Unmeasured", "Verdict")
DESIGN_ZERO = ("Failed", "Missing", "Extra", "Unmeasured")
CAUSE_LINE = re.compile(r"\bcause\W{0,3}:\**\s*([a-z][a-z ]*)", re.I)
# A posted video: an inline <video> or a bare GitHub attachment URL alone on its line (images are <img> or ![]()).
VIDEO = re.compile(r"<video\s|^\s*https://github\.com/user-attachments/assets/\S+\s*$", re.I | re.M)
# references/screenshot-review.md § Verification run videos: the labels each run block and the section carry.
RUN_LABELS = ("Findings:", "Fixed during review:", "Not covered:", "Sources:")
COMPARISON_ORDER = ("CHANGED", "AFFECTED", "UNCHANGED")
# references/testing-strategy.md § Regression check: a row's result, and the file statuses that need a row.
REGRESSION_OK = re.compile(r"\b(?:PASS|INTENDED)\b")
# The column holding each row's proof: a base-vs-head test or screenshot comparison, never empty.
EVIDENCE_COLUMN = re.compile(r"base[- ]vs[- ]head", re.I)
# references/tldr-report-formats.md § Before/after TLDR: the table header names Before, After and Why, in order.
TLDR_HEADER = re.compile(r"^\s*\|[^\n]*\bBefore\b[^\n]*\|[^\n]*\bAfter\b[^\n]*\|[^\n]*\bWhy\b[^\n]*\|", re.M | re.I)
# /sk:ship-pr § Rewrite the body when the PR changes: the Test matrix heading names the head it describes.
HEAD_NAMED = re.compile(r"\bhead\W{0,3}([0-9a-f]{7,40})\b", re.I)
class Seen(str):
    """A missing-row string for something that was seen to fail, not for evidence that is absent. The code that builds the row
    says which it is, and record_result keeps that beside the row: no agent and no order leaves a seen failure open."""


class Unproven(Seen):
    """A Seen row for one of two things that were not done: an old build nobody walked, a test too weak to fail. No agent leaves it open
    either, but his own merge order goes past it: record_result keeps every other Seen row apart, as `red`. A BLOCKED anywhere else may
    stand beside a failure, so it is none of these (25 Dec 2026: three versions that weighed the words beside it each let a real failure through)."""


NOT_WALKED = re.compile(r"\W*(?:(?:(?:because )?(?:it was|it is|this build was|the walk (?:on (?:a|the|this) (?:mac|phone|iphone|device|simulator) )?(?:is|was|has)) )?(?:queued(?: and has)? )?"
                        r"(?:not(?: yet)? (?:walked|run|started|finished)|never walked|no (?:phone|device|simulator|mac)(?: here| free| attached)?))?\W*", re.I)


FAIL_WORD = re.compile(r"\bFAIL(?:ED|S|URE)?\b")
REGRESSION_BAD = re.compile(r"\b(?:FAIL|REGRESSED)\b")
# A section's own verdict that something failed or was not proven. The last verdict of a row or line counts, not every word in it.
BAD_WORD = r"(?:FAIL(?:ED|S|URE)?|BLOCKED|REGRESSED|BROKEN|UNTESTED|(?:NOT |UN)VERIFIED|NOT (?:TESTED|CHECKED|PROVEN))"
# In small letters it is a verdict only at the start, with nothing or a stop behind it.
SAID_BAD = re.compile(r"\W*(?:[1-9]\d* )?(?i:" + BAD_WORD + r"|PARTIAL(?:LY)?|KO|DO(?:ES)?(?:N'T| NOT) WORK|DID(?:N'T| NOT) (?:PASS|WORK))\W*(?:$|[.,;(])"
                      r"|\W*[\u274c\u2717]")
# No failure: a count of none, one that was expected or is the state before the change, somebody who was kept out.
NO_FAILURE = re.compile(r"\b(?i:0|no|zero|never|cannot|can't|would|should|could|expected(?: to)?) " + BAD_WORD + r"\b"
                        r"|\b(?i:" + BAD_WORD + r"|FAILURES?)\W{0,3}(?i:0\b|none\b|zero\b)"
                        r"|\b" + BAD_WORD + r"\W{1,3}(?i:(?:as )?expected|without|on (?:the )?(?:main|base|old)|40[0-9]|until the new)\b"
                        r"|\bBLOCKED\W{1,3}(?i:with|by)\b|\b" + BAD_WORD + r"[/-]\w+")
KEPT_OUT = re.compile(r"\W*(?!BLOCKED)(?i:blocked)\b(?!\W*(?::|(?i:until|on|waiting|because|needs?|no|not|missing)\b))")
# Where a failure in capitals is a verdict inside a longer text: a count of them, or the start or the short end of a clause.
BAD_PLACE = re.compile(r"(?:^\W*|[,.;:(]\W*|\b(?:but|however|except|then)\b\W*(?:\w+\W+){0,3}|\b[1-9]\d*(?: of \d+)?(?: [a-z]+){0,3} )(?:(?:and|but) )?(" + BAD_WORD + r")\b"
                       r"|(?:^|[,.;:(])\W*(?:(?!(?:stays?|is|are|was|shows?|as|a|the) )[\w-]+ ){1,3}(" + BAD_WORD + r")\W*(?:$|[,.;)])")
SOME_PASS = re.compile(r"PASS(?:ED|ES)? (?:for|on) (?!this\b|[0-9a-f]{7})")
DECIDES = re.compile(r"\W*(?:overall |final )?(?:verdict|result|pass\W{0,3}fail)\W*", re.I)
VERDICT_COLUMN = re.compile(r"verdict|result|status|outcome|pass\W{0,3}fail|^\W*(?:head|after|this pr)\b", re.I)
# What was red before the change is the point of a fix, no verdict on it.
BEFORE_NAME = re.compile(r"^\W*(?:base(?!.*head)|before(?!.*after)|main|old(?! build))\b|without|not covered|residual risk", re.I)
PASS_WORD = re.compile(r"(?<!\d )(?<!not )(?<!no )(?<!to )(?<!would )(?<!should )(?<!must )(?<!until )\bPASS(?:ED|ES)?\b")
REPAIRED = re.compile(r"before the (?:fix|change|repair)|\b(?:fixed|repaired)\b|\b(?:then|now)\W+PASS|(?:→|->)\W*PASS|"
                      r"PASS(?:ED|ES)?\W+(?:after|now|again|since)\b|\bre-?(?:run|ran|read|walked|checked)\b|\b(?:read|run|walked) again\b", re.I)
AT_COMMIT = re.compile(r"\b(?:on|at|head)\W{1,3}([0-9a-f]{7,40})\b", re.I)


def names_head(text, head, carry):
    """True: this head (or one its evidence carries from) is named; False: only another commit is; None: no commit is."""
    named = [n.lower() for n in AT_COMMIT.findall(text)]
    if re.search(r"\bthis head\b", text, re.I) or any(head and head.lower().startswith(n) or carry and carry(n) for n in named):
        return True
    return False if named else None


def last_verdict(text, head=None, carry=None, guards=False, word=None):
    """"FAIL", "PASS" or "": the last verdict of a cell or line. A PASS for some of them, or on another commit, ends no failure.
    `guards`: the section tells who is kept out, so a plain "blocked" is what it wants. `word`: it is a failure wherever it stands."""
    text = NO_FAILURE.sub(lambda m: "." * len(m[0]), text)
    bad = [m.start() for m in word.finditer(text)] if word else [m.start(1) if m[1] else m.start(2) for m in BAD_PLACE.finditer(text)]
    if not bad and not word and SAID_BAD.match(text) and not (guards and KEPT_OUT.match(text)):
        bad = [0]
    good = [m.start() for m in PASS_WORD.finditer(text)]
    if not bad:
        return "PASS" if good else ""
    after = text[good[-1]:] if good and good[-1] > bad[-1] else ""
    return "PASS" if after and names_head(after, head, carry) is not False and (REPAIRED.search(text) or not SOME_PASS.match(after)) else "FAIL"


def row_fails(header, row, head, carry, guards):
    """(does this table row end on a failure, is that only a small word in a column of states). A verdict column behind it decides."""
    bad, soft = False, False
    for i, cell in enumerate(row):
        column = header[i] if i < len(header) else ""
        if BEFORE_NAME.search(column) or i == 0 and not re.search(r"verdict|result", column, re.I):
            continue  # the first cell names the row: a status FAILED counted there is data
        said = last_verdict(cell, head, carry, guards)
        if said == "FAIL" and (VERDICT_COLUMN.search(column) or re.match(r"\W*(?:" + BAD_WORD + r"|(?i:not verified))\b", cell)):
            soft = not re.search(BAD_WORD, cell) and bool(re.search(r"stat(?:e|us)", column, re.I)) and (soft or not bad)
            bad = True
        elif said == "PASS" and DECIDES.fullmatch(column) and names_head(cell, head, carry) is not False:
            bad = soft = False
    return bad, soft


def own_failures(text, head=None, carry=None, guards=False):
    """What a section itself records as failed, blocked or not verified: [the row or line's name]. A quoted log, a code block and
    a column or label for the state before the change do not count. One the section later shows repaired and read again on this
    head is closed."""
    lines = [("" if ln.lstrip().startswith(">") else ln) for ln in prose_mask(text or "", False).splitlines()]
    cells = lambda row: [c.strip() for c in re.split(r"(?<!\\)\|", row.strip().strip("|"))]
    found, header, passes = [], None, -1
    for n, line in enumerate(lines):
        if re.match(r"^\s*\|.*\|\s*$", line):
            row = cells(line)
            if header is None:
                header = row
                continue
            bad, soft = row_fails(header, row, head, carry, guards)
            if bad:
                found.append((n, row[0], soft))
            continue
        header = None
        plain = re.sub(r"[*_`]", "", line).strip(" -+\t")
        label, colon, value = plain.partition(":")
        if colon and len(label) <= 90 and BEFORE_NAME.search(label):
            continue
        stated = re.search(r"\bVerdict(?:\W{0,3}:|\W+(?=(?:FIX|FAIL|BLOCKED|PASS)\b))(.*)", plain, re.I)
        if stated:
            label, said = "Verdict", "FAIL" if re.match(r"\W*FIX\b", stated[1]) else last_verdict(stated[1], head, carry, guards)
            passes = n if said == "PASS" else passes
        elif colon and len(label) <= 90:
            said = last_verdict(value, head, carry, guards)
            if re.fullmatch(r"(?i:fail(?:ed|ures?)?|regressed|broken)", label) and re.match(r"\W*[1-9]", value) or re.search(r"\bdid(?:n't| not) pass$", label):
                said = "FAIL"
        else:
            label, counted = "", re.match(r"(?:[1-9]\d*(?: of \d+)?(?: [a-z]+){0,3} )?(?:FAIL(?:ED)?|BLOCKED|NOT VERIFIED)\b(?![/-]\w)", plain)
            said = last_verdict(plain, head, carry, guards) if counted else ""
        if said == "FAIL":
            found.append((n, label or plain[:60], False))
    return [name for at, name, soft in found if not (soft and passes > at) and not closed_later(lines[at + 1:], name, len(found) == 1, head, carry)]


def closed_later(lines, name, alone, head=None, carry=None):
    """Does a later line of the section give this row or label its PASS on this head, or the only failure its repair?"""
    key = re.sub(r"\W+", " ", name).strip().lower()
    for ln in lines:
        good = PASS_WORD.search(ln)
        if (good and not re.search(r"\b" + BAD_WORD + r"\b", ln[good.end():]) and names_head(ln, head, carry)
                and (key and key in re.sub(r"\W+", " ", ln).lower() or alone and REPAIRED.search(ln))):
            return True
    return False


def without_unwalked(text):
    """The text without the lines that say one old build was not walked, and nothing else: once with an empty line in their place, which
    keeps two tables apart, and once with none, which keeps one table whole. A failure in either reading counts."""
    def unwalked(line):
        said = OLD_BUILD.fullmatch(line.strip().lstrip("-*+ ").strip("*_` "))
        return said and said[1].upper() == "BLOCKED" and NOT_WALKED.fullmatch(said[2])
    lines = [None if unwalked(ln) else ln for ln in text.splitlines()]
    return ["\n".join(ln or "" for ln in lines).strip(), "\n".join(ln for ln in lines if ln is not None).strip()]


def check_own_verdicts(found, body, missing, head=None, carry=None):
    """A Seen row for each section that records its own failure, unless one of its rows says so already."""
    price = PRICE_HEADING.search(body or "")
    rest = body[price.end():] if price else ""
    nxt = re.search(r"^#{1,6}\s", rest, re.M)
    security = [ln for ln in prose_mask(found.get("Review") or "", False).splitlines() if re.match(r"[\s*_>#-]*Security\b[^:|]{0,80}:", ln)]
    texts = {row: found.get(row) for row in ("Prod data", "Value safety", "Deploy safety", "Regression check", "Parity")}
    texts.update({"Price match": rest[:nxt.start()] if nxt else rest, "Security": "\n".join(security)})
    out = []
    for row, text in texts.items():
        names = own_failures(text, head, carry, row in ("Value safety", "Security"))
        if names and not any(isinstance(m, Seen) and not isinstance(m, Unproven) and m.startswith(row + ":") for m in missing):
            if (any(isinstance(m, Unproven) and m.startswith(row + ":") for m in missing)
                    and not any(own_failures(rest, head, carry, row in ("Value safety", "Security")) for rest in without_unwalked(text or ""))):
                continue  # the build nobody walked has its own row; the rest reads as it would without that line
            out.append(Seen(f"{row}: it records FAIL, BLOCKED or not verified itself ({'; '.join(n[:50] for n in names[:3])}); repair it, read it "
                            "again and write the PASS with this head behind it"))
    return out
# references/testing-strategy.md § Prove each test fails without the change: on a Standard or Deep PR each
# COVERED row of the Test matrix table names how its test was seen to fail; a mutant the test passed survived.
FAILS_COLUMN = re.compile(r"fails without", re.I)
COVERED_ROW = re.compile(r"\bCOVERED\b")
SURVIVED = re.compile(r"surviv|\bmutant\b[^|;]*:\s*\**PASS", re.I)
PRE_EXISTING = ("modified", "renamed", "removed", "changed")
COLLAPSED = re.compile(r"<details(?![^>]*\bopen\b)[^>]*>", re.I)
# A posted image in the body markdown: a Markdown image (group 1 its alt, group 2 its URL) or an <img> tag.
# An empty-alt `![](url)` is the attachment form of a video (references/screenshot-review.md), never counted.
MD_IMAGE = re.compile(r"!\[((?:\\.|[^\]\\\n])*)\]\(\s*<?([^\s)>]+)>?(?:\s+\"[^\"\n]*\")?\s*\)")
IMG_TAG = re.compile(r"<img\b", re.I)
# Status badges a CI or review bot appends to the PR body: never evidence the author posted, so prose_mask
# blanks them. Matched by the bot's own asset host, never by a blanket <img> skip (the fix for a Blacksmith
# codesmith footer badge read as an unsized evidence image, 2026-12-04).
BOT_BADGE_HOSTS = ("pr-comments-assets.blacksmith.sh",)
BOT_BADGE = re.compile(r"<img\b[^>]*\bsrc=\"https://(?:" + "|".join(map(re.escape, BOT_BADGE_HOSTS))
                       + r")/[^\"]*\"[^>]*>", re.I)
THREADS_QUERY = """query($owner:String!,$name:String!,$pr:Int!,$after:String){
  repository(owner:$owner,name:$name){pullRequest(number:$pr){
    reviewThreads(first:100,after:$after){nodes{isResolved} pageInfo{hasNextPage endCursor}}}}}"""


def normalize(text):
    text = re.sub(r"^[^0-9A-Za-z]+", "", text.strip().rstrip("#").strip())
    return text.replace("TL;DR", "TLDR").replace("tl;dr", "tldr").lower()


def headings(body):
    """(level, normalized text, line index) for every ATX heading outside a code fence."""
    out, fence = [], None
    lines = body.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if m:
            mark = m.group(1)
            if fence is None:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence):
                fence = None
            continue
        if fence is None:
            h = re.match(r"^\s{0,3}(#{1,6})\s+(.*)$", line)
            if h:
                out.append((len(h.group(1)), normalize(h.group(2)), i))
    return out, lines


def matches(text, canonical):
    want = canonical.lower()
    return text == want or (text.startswith(want) and not text[len(want)].isalpha())


def sections(body):
    """Row name -> section text (heading to the next heading of the same or a higher level)."""
    found, lines = headings(body)
    out = {}
    for n, (level, text, start) in enumerate(found):
        for row, canonical in SECTIONS.items():
            if row in out or not matches(text, canonical):
                continue
            end = next((s for lv, _, s in found[n + 1:] if lv <= level), len(lines))
            out[row] = "\n".join(lines[start + 1:end])
    return out, found


def has_table(text):
    return re.search(r"^\s*\|.*\|\s*$\n^\s*\|[\s:|-]*-[\s:|-]*\|\s*$\n^\s*\|.*\|", text, re.M) is not None


def count_of(text, label):
    pat = re.escape(label) + ("S?" if label == "GAP" else "")
    return re.search(r"\d+\s*\**\s*" + pat + r"\b|\b" + pat + r"\**\s*[:=]?\s*\**\s*\d+", text)


def route_reason(text):
    """True when the no-surface reason (the text before any Checked outputs clause) rests on a new-screen test."""
    return ROUTE_REASON.search(re.split(r"checked outputs", text, maxsplit=1, flags=re.I)[0]) is not None


def reasoned_na(text):
    """A doesn't-apply verdict with a reason: the line naming it carries 5+ other words."""
    for line in text.splitlines():
        if DOES_NOT_APPLY.search(line) and len(DOES_NOT_APPLY.sub(" ", line).split()) >= 5:
            return True
    return False


def recorded(text, word, failed):
    """The open row for a section whose text holds `word`: a seen failure when its last verdict failed. A failure the text explains
    or shows repaired stays an open row; nothing it says takes the row away."""
    return [(Seen if failed else str)(text)] if word or failed else []


def failing_rows(text, head=None, carry=None):
    """The table rows that end on a FAIL or REGRESSED, outside a base or before column and not repaired since."""
    lines, header, out = prose_mask(text, False).splitlines(), None, []
    for n, line in enumerate(lines):
        if not re.match(r"^\s*\|.*\|\s*$", line):
            header = None
            continue
        cells = line.strip().strip("|").split("|")
        if header is None:
            header = cells
        else:
            bad = False
            for column, cell in zip(header + [""] * len(cells), cells):
                said = "" if BEFORE_NAME.search(column) else last_verdict(cell, head, carry, word=REGRESSION_BAD)
                bad = said == "FAIL" or bad and not (said == "PASS" and DECIDES.fullmatch(column))
            if bad:
                out.append((n, cells[0]))
    return [name for n, name in out if not closed_later(lines[n + 1:], name, len(out) == 1, head, carry)]


def check_regression(text, modified, light=False, head=None, carry=None):
    """Missing-row strings for the Regression check section; modified = pre-existing paths the PR changes.

    light: a Light PR, whose rows need PASS or INTENDED but no Base-vs-head evidence column.
    """
    if text is None:
        return [no_heading("Regression check")]
    rows = [ln for ln in text.splitlines() if re.match(r"^\s*\|.*\|\s*$", ln)]
    out = []
    out += recorded("Regression check: a row records FAIL", any(REGRESSION_BAD.search(r) for r in rows), failing_rows(text, head, carry))
    if not modified:
        if not has_table(text) and not reasoned_na(text) \
                and not re.search(r"no pre-?existing file", text, re.I):
            out.append("Regression check: no table and no stated no-pre-existing-file reason")
        return out
    if not has_table(text):
        return out + ["Regression check: no table for the PR's modified pre-existing files"]
    cells = lambda row: [c.strip() for c in row.strip().strip("|").split("|")]
    header = next((cells(r) for r in rows if any(EVIDENCE_COLUMN.search(c) for c in cells(r))), None)
    column = next((i for i, c in enumerate(header or []) if EVIDENCE_COLUMN.search(c)), None)
    if column is None and not light:
        out.append("Regression check: the table has no Base-vs-head evidence column")
    unlisted, unresolved, unevidenced = [], [], []
    for path in modified:
        hits = [r for r in rows if path in r.replace("`", "")]
        if not hits:
            unlisted.append(path)
            continue
        if not any(REGRESSION_OK.search(r) for r in hits):
            unresolved.append(path)
        if column is not None and not any(
            len(cells(r)) > column and cells(r)[column] not in ("", "-", "–", "—") for r in hits
        ):
            unevidenced.append(path)
    if unlisted:
        shown = ", ".join(unlisted[:5]) + (f" and {len(unlisted) - 5} more" if len(unlisted) > 5 else "")
        out.append(f"Regression check: no row for {len(unlisted)} modified pre-existing file(s): {shown}")
    if unresolved:
        out.append("Regression check: no PASS or INTENDED result for " + ", ".join(unresolved[:5]))
    if unevidenced:
        out.append("Regression check: no base-vs-head evidence for " + ", ".join(unevidenced[:5]))
    return out


# references/testing-strategy.md § Regression check: the No-regression block every PR posts at every tier.
NO_REGRESSION = re.compile(r"(?:^|\n)[\s*_>#-]*No-regression\W{0,3}:", re.I)
NO_REGRESSION_PATHS = ("Happy paths", "Paid paths")
NO_REGRESSION_VERDICTS = ("Speed and results", "Errors", "Loading screens", "Blocked steps")
NO_REGRESSION_VERDICT = re.compile(r"^\**\s*(PASS|INTENDED|N/A)\b\**\W*((?:\S+\s*){3,})", re.I)


def check_no_regression(text):
    """Missing-row strings for the No-regression block in the Regression check section."""
    if text is None:
        return []
    found = NO_REGRESSION.search(text)
    if not found:
        return ["Regression check: no 'No-regression:' block (Happy paths, Paid paths, Speed and results, "
                "Errors, Loading screens, Blocked steps; references/testing-strategy.md § Regression check)"]
    block, out = text[found.end():], []
    absent = [label for label in NO_REGRESSION_PATHS if not labelled(block, label)]
    if absent:
        out.append("Regression check: the No-regression block has no " + ", ".join(f"'{a}:'" for a in absent)
                   + " line (each path with its test on base and head, or 'none: <why>')")
    for label in NO_REGRESSION_VERDICTS:
        line = re.search(r"(?:^|\n)[\s*_>-]*" + re.escape(label) + r"\W{0,3}:\**[ \t]*([^\n]*)", block, re.I)
        if not line:
            out.append(f"Regression check: the No-regression block has no '{label}:' line")
        elif not NO_REGRESSION_VERDICT.match(line.group(1).strip()):
            out.append(f"Regression check: the No-regression '{label}:' line needs PASS, INTENDED or N/A "
                       "followed by 3 or more words of evidence")
    return out


PART_COLUMNS = ("Verdict", "Mainstream", "Regression")
LINK = re.compile(r"https?://|\]\(")


def check_reuse(body):
    """Missing-row strings for the Reuse table; the parser is hooks/mainstream-first-guard.py reuse_errors."""
    return ["Reuse: " + e for e in REUSE.reuse_errors(body)]


def check_part_verdicts(text):
    """Missing-row strings for a posted Part verdicts section (references/tldr-report-formats.md)."""
    if text is None:
        return []
    if not has_table(text):
        return ["Part verdicts: no table (needs: " + NEEDS["Part verdicts"] + ")"]
    rows = [ln for ln in text.splitlines() if ln.strip().startswith("|")]
    header = rows[0].lower()
    out = []
    absent = [c for c in PART_COLUMNS if c.lower() not in header]
    if absent:
        out.append("Part verdicts: the table header has no " + ", ".join(absent) + " column")
    if header.count("judge") < 2:
        out.append("Part verdicts: fewer than two judge columns (one per provider)")
    unlinked = [r for r in rows[2:] if not LINK.search(r)]
    if unlinked:
        out.append(f"Part verdicts: {len(unlinked)} row(s) with no primary-source link")
    return out


def check_value_safety(text, deep, head=None, carry=None):
    """Missing-row strings for the Value safety section; required when the Test matrix names the deep tier."""
    if text is None:
        return [no_heading("Value safety")] if deep else []
    if TIER_SKIP.search(text) or (reasoned_na(text) and not any(
            re.search(r"^[\s|*>-]*" + re.escape(label), text, re.I | re.M) for label in VALUE_LABELS)):
        return []
    out = []
    lines = {}
    for label in VALUE_LABELS:
        hit = re.search(r"^[\s|*>-]*" + re.escape(label) + r"\b.*$", text, re.I | re.M)
        if hit:
            lines[label] = hit.group(0)
    absent = [label for label in VALUE_LABELS if label not in lines]
    if absent:
        out.append("Value safety: no " + ", ".join(label + ":" for label in absent) + " line")
    said = [line for label, line in lines.items() if label != "Residual risk"]
    out += recorded("Value safety: a line records a FAIL", any(re.search(r"\bFAIL(?:ED|S)?\b", line) for line in said),
                    any(last_verdict(line, head, carry, word=FAIL_WORD) == "FAIL" for line in said))
    replay = lines.get("Incident replay")
    if replay and not re.search(r"\b\d+\s*/\s*\d+\b", replay) and not reasoned_na(replay):
        out.append("Value safety: the Incident replay line has no N/N count and no doesn't-apply reason")
    lifecycle = lines.get("Provider lifecycle")
    # A count line ("11 rows: 10 SAFE, 1 N/A") is not a does-not-apply, and a posted matrix is always checked.
    counted = re.search(r"\d+\s+(?:SAFE|GAPS?|N/A)\b", lifecycle or "")
    if lifecycle and (counted or not reasoned_na(lifecycle) or LIFECYCLE_HEADING.search(text)):
        out += check_lifecycle_matrix(text)
    return out


def check_lifecycle_matrix(text):
    """Missing-row strings for the ### Provider lifecycle case matrix inside Value safety."""
    hit = LIFECYCLE_HEADING.search(text)
    if not hit:
        return ["Value safety: no ### Provider lifecycle case matrix (Case | Provider doc | Verdict | Evidence)"]
    body = text[hit.end():]
    nxt = re.search(r"^#{1,6}\s", body, re.M)
    body = body[:nxt.start()] if nxt else body
    rows = []
    for ln in body.splitlines():
        if ln.strip().startswith("|"):
            rows.append(ln)
        elif rows and ln.strip():
            break  # the first table after the heading is the matrix
    cases = rows[2:] if len(rows) >= 2 and re.fullmatch(r"[\s:|-]*-[\s:|-]*", rows[1].strip()) else []
    out = []
    if len(cases) < PROVIDER_CASES:
        out.append(f"Value safety: the Provider lifecycle matrix has {len(cases)} row(s); every documented "
                   f"category needs one, {PROVIDER_CASES} minimum")
    if any(not LINK.search(r) for r in cases):
        out.append("Value safety: a Provider lifecycle row has no provider doc link")
    header = [c.strip().lower() for c in rows[0].strip().strip("|").split("|")] if rows else []
    col = next((i for i, c in enumerate(header) if "verdict" in c), None)

    def verdict(row):
        cells = row.strip().strip("|").split("|")
        return LIFECYCLE_VERDICT.search(cells[col] if col is not None and col < len(cells) else row)
    verdicts = [verdict(r) for r in cases]
    if any(v is None for v in verdicts):
        out.append("Value safety: a Provider lifecycle row has no SAFE, GAP or N/A verdict")
    if any(v and v.group(1).startswith("GAP") for v in verdicts):
        out.append("Value safety: a Provider lifecycle row is an open GAP")
    return out


# references/git-pr-deploy.md § Deploy safety check 4: a native app's installed builds call the backend.
NATIVE_DIRS = ("ios", "android")
# A file no installed build runs or loads: tests, docs, CI config and the native apps themselves.
NOT_SERVED = re.compile(r"(^|/)(tests?|e2e|__tests__|docs|dev-docs|\.github)/|[._-](test|spec)\.[a-z]+$|"
                        r"_test\.[a-z]+$|\.md$")
VERSION_TABLE = re.compile(r"^\s*\|[^\n]*\bversion\b[^\n]*\|[^\n]*\b(share|installs)\b", re.I | re.M)
OLD_BUILD = re.compile(r"Old build \S+(?: \(\d+\))? against the new backend: (PASS|BLOCKED)\b(.*)", re.I)
NOT_REACHED = re.compile(r"Installed builds: not reached,\s*\S+(?:\s+\S+){2,}", re.I)
WAITS = re.compile(r"Waits for the new build:\s*\S", re.I)
# A code read stands in for the old-build walk only while no contract an old build calls changes: the line
# names the read and the batched pre-release test of the new build (Simon, 17 Nov 2026).
CODE_READ = re.compile(r"Installed builds: code read,[^\n]*\bno\b[^\n]*\bcontract\b[^\n]*\bbatched\b[^\n]*\S", re.I)
# A file that defines a contract an installed build calls: a native-web bridge, a server route or function,
# a database schema or migration, or a shared schema file.
CONTRACT_PATH = re.compile(r"bridge|(^|/)(db|migrations?|functions|api|routes?|graphql|proto|openapi|schemas?)/|"
                           r"\.(sql|proto|graphql)$|(^|/)(openapi|schema)\.[a-z]+$", re.I)
# references/git-pr-deploy.md § Deploy safety check 5: a route that walks provider data in one request.
LONG_RUN_PATH = re.compile(r"backfill|replay|reprocess|resync|reindex|re-?import|bulk[-_]?(?:import|update|sync)", re.I)
PLATFORM_LIMIT = re.compile(r"Platform limit\W{0,3}:[^\n]*", re.I)
DURATION = re.compile(r"\b\d[\d.,]*\s*(?:ms|s|sec|secs|seconds?|min|mins|minutes?|h|hours?)\b", re.I)
CHUNKED = re.compile(r"\b(?:chunk\w*|since|until|cursor|window\w*|batch\w*|pages?)\b", re.I)
BOUNDED = re.compile(r"\bconcurrency\W{0,3}\d+|\b\d+\s+at a time\b|\bat most \d+ (?:at once|in flight|concurrent)", re.I)
PLATFORM_MSG = ("Deploy safety: the diff changes a long-running route ({}) and the body has no 'Platform limit:' line "
                "naming the run time at production volume against the platform's limit, or chunking with bounded "
                "concurrency (references/git-pr-deploy.md § Deploy safety check 5)")
APP_BUILD = re.compile(r"(?:No app build needed|Needs an app build)\W{0,3}:\**[ \t]*\S+(?:[ \t]+\S+){2,}", re.I)
# references/git-pr-deploy.md § A merge word runs the Deploy TLDR: a step never waits on a second yes.
SECOND_APPROVAL = re.compile(r"\bonly (?:on|after|with|once) [^\n.,;]{0,25}?\b(?:word|yes|go-?ahead|say-?so)\b|"
                             r"\bnot part of (?:this|the) (?:merge|deploy)\b|"
                             r"\b(?:separate|second) (?:approval|yes|go-?ahead|confirmation)\b", re.I)
SECOND_APPROVAL_MSG = ("Deploy TLDR: a step waits on a second approval ('{}'); Simon's merge word runs every "
                       "step, so write it as a numbered step or state its trigger condition "
                       "(references/git-pr-deploy.md § A merge word runs the Deploy TLDR)")
APP_BUILD_MSG = ("Deploy TLDR: no app build line for the native app ('No app build needed: <why>' or "
                 "'Needs an app build: <which parts wait for it>'; references/git-pr-deploy.md § Deploy "
                 "safety check 4)")


def ships_native_app(root_dirs):
    """Whether the repo ships a native app, so every PR states whether it needs an app build."""
    return any(d in root_dirs for d in NATIVE_DIRS)


def reaches_installed_builds(changed, root_dirs, ignore=()):
    """Whether a PR changes a file the installed native builds call or load.

    ignore: the project's installedBuilds.pathsIgnore globs, files no installed build calls or loads.
    """
    natives = [d for d in NATIVE_DIRS if d in root_dirs]
    if not natives:
        return False
    return any(not f.startswith(tuple(d + "/" for d in natives)) and not NOT_SERVED.search(f)
               and not (ignore and monitoring_only().matches_any(f, ignore))
               for f in changed)


def monitoring_only():
    """bin/monitoring_only.py, the owner of the strict project-entry read and its path globs."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import monitoring_only as mo
    return mo


def installed_ignore(repo):
    """(globs, warning): the project's installedBuilds.pathsIgnore. Any read or shape error ignores nothing."""
    try:
        mo = monitoring_only()
        manifest, error = mo.project_manifest(repo)
    except Exception as exc:  # an unreadable overlay never loosens the gate
        return (), f"installedBuilds.pathsIgnore not read ({exc}); every runtime file counts"
    if error:
        return (), f"installedBuilds.pathsIgnore not read ({error}); every runtime file counts"
    raw = (manifest or {}).get("installedBuilds")
    if raw is None:
        return (), ""
    globs = raw.get("pathsIgnore") if isinstance(raw, dict) else None
    error = mo.validate_globs(globs, "installedBuilds.pathsIgnore")
    if error:
        return (), f"{error}; every runtime file counts"
    return tuple(globs), ""


def contract_files(changed):
    """The changed runtime files that define a contract an installed build calls (CONTRACT_PATH)."""
    return [f for f in changed if CONTRACT_PATH.search(f) and not NOT_SERVED.search(f)
            and not f.startswith(tuple(d + "/" for d in NATIVE_DIRS))]


def check_installed_builds(safety, light=False, contracts=()):
    """Missing-row strings for the installed-build lines in Deploy safety (check 4).

    light: the PR is Light tier, so a reasoned not-reached line alone passes.
    contracts: changed files defining a contract old builds call; while empty, a code-read line passes.
    """
    text = safety or ""
    if light and NOT_REACHED.search(text) and not OLD_BUILD.findall(text):
        return []
    if CODE_READ.search(text) and not OLD_BUILD.findall(text):
        if not contracts:
            return []
        return ["Deploy safety: the diff changes a contract old builds call (" + ", ".join(contracts[:3])
                + "), so a code read does not replace the old-build check; walk each in-use build "
                "(references/git-pr-deploy.md § Deploy safety check 4)"]
    missing = []
    if not VERSION_TABLE.search(text):
        missing.append("Deploy safety: no installed-version table (| version | share |) for the native app")
    lines = OLD_BUILD.findall(text)
    if not lines and not NOT_REACHED.search(text):
        missing.append("Deploy safety: no 'Old build <version> against the new backend: PASS' line and no "
                       "'Installed builds: not reached, <why>' line")
    for ln, verdict, rest in [(ln, *said) for ln in text.splitlines() for said in OLD_BUILD.findall(ln)]:
        if verdict.upper() == "BLOCKED":
            missing.append((Seen if any(without_unwalked(ln)) else Unproven)("Deploy safety: an installed build was not walked (BLOCKED" + rest.rstrip()[:120]
                                + "); record the gate BLOCKED, never PASS"))
    if not WAITS.search(text):
        missing.append("Deploy safety: no 'Waits for the new build:' line (the behaviours gated on the new "
                       "build, or none)")
    return missing


def long_run_files(changed):
    """The changed runtime files that define a backfill, replay or bulk route (LONG_RUN_PATH)."""
    return [f for f in changed if LONG_RUN_PATH.search(f) and not NOT_SERVED.search(f)]


def check_ship_live(deploy_tldr):
    """references/git-pr-deploy.md § Ship live by default: a Deploy TLDR never leaves a new feature switched off
    unless a step quotes Simon's keep-off."""
    found = ship_on.problems(deploy_tldr)
    return [ship_on.message(found, "Deploy TLDR")] if found else []


def check_platform_limit(body, changed):
    """Missing-row strings for check 5: a long-running route states how it fits the platform's request limit."""
    routes = long_run_files(changed)
    if not routes:
        return []
    for line in PLATFORM_LIMIT.findall(body or ""):
        if (len(DURATION.findall(line)) >= 2 or (CHUNKED.search(line) and BOUNDED.search(line))
                or reasoned_na(line)):
            return []
    return [PLATFORM_MSG.format(", ".join(routes[:3]))]


def walk_trigger(changed):
    """'native' or 'payment' when a deep PR's changed files require a real-client walk; None otherwise."""
    served = [f for f in changed if not NOT_SERVED.search(f) and not NATIVE_TEST.search(f)]
    if any(NATIVE_CODE.search(f) for f in served):
        return "native"
    if any(PAYMENT_PATH.search(f) for f in served):
        return "payment"
    return None


def check_walk_required(walk, trigger):
    """Missing-row strings when a deep native or payment PR's walk line names no real-client walk."""
    env = NATIVE_ENV if trigger == "native" else WALK_ENV
    client = "simulator or device" if trigger == "native" else "simulator, device, browser or local-stack"
    where = f"the {client} walks"
    scope = "native app code" if trigger == "native" else "a payment or entitlement path"
    if any(reasoned_na(w) and NO_JOURNEY.search(w) for w in walk):
        return []
    passed = [w for w in walk if re.search(r"\bPASS\b", w)]
    if not passed:
        return [f"Test matrix: this deep PR touches {scope}, so the Real-environment walk names {where} "
                "that ran, each with PASS or FAIL, or a does-not-apply naming why no user journey changed; "
                "a step the local stack cannot reach is a 'not run:' row, never the line's N/A "
                "(references/testing-strategy.md § Pre-merge end-to-end on a local stack)"]
    if not any(env.search(w) for w in passed):
        return [f"Test matrix: the Real-environment walk names no {client} walk for a deep PR touching {scope}"]
    if any(UNIT_TESTS.search(w) and not WALKED.search(w) for w in passed):
        return ["Test matrix: the Real-environment walk rests on unit tests; unit tests are not a walk "
                "(keep them in the results table and name the journeys walked)"]
    return []


def table_blocks(text):
    """Each Markdown table in text as a list of its pipe lines, header first."""
    blocks, cur = [], []
    for ln in text.splitlines() + [""]:
        if re.match(r"^\s*\|.*\|\s*$", ln):
            cur.append(ln)
        elif cur:
            blocks.append(cur)
            cur = []
    return blocks


def check_runs_above_screenshots(order):
    """The comparison video's section sits directly above ## Screenshots (Simon, 2026-12-04): the one
    player is the first evidence a reviewer meets, the static pairs follow it."""
    at = next((n for n, (_, text, _) in enumerate(order) if matches(text, SECTIONS["Screenshots"])), None)
    if at is None:
        return []
    level = order[at][0]
    above = next((text for lv, text, _ in reversed(order[:at]) if lv <= level), "")
    if matches(above, SECTIONS["Verification runs"]):
        return []
    return ["Verification runs: place this section (the comparison video) directly above ## Screenshots"]


# references/screenshot-review.md § One current evidence set: the body holds ONE Screenshots and ONE Verification
# runs section and ONE video, all for the current head; a later push replaces them in place, and an older set
# stays reachable through the body's edit history (the fix for a PR whose follow-up pushes stacked evidence).
EVIDENCE_HEADINGS = ("screenshots", "verification runs", "verification run")
ONE_SET_FIX = "python3 ~/.agents/bin/pr-evidence.py one-set"
# A PR comment a workflow posted as evidence: the skill's marker, or its first line naming the evidence
# ("Head 8e46e85. Before and after at phone width", "Comparison video, base main", "Phone-width shots").
EVIDENCE_COMMENT = re.compile(r"<!--\s*sk:screenshot-changes\s*-->|\A[^\n]*\b(?:screenshots?|shots|verification runs?|"
                              r"evidence|before (?:and|&) after|before/after|comparison video|follow-up)\b", re.I)
MEDIA = re.compile(r"user-attachments/assets/|<img\s|<video\s", re.I)


def evidence_blocks(order):
    """(level, text, line) of every level-1/2 Screenshots or Verification runs heading."""
    return [(lv, text, i) for lv, text, i in order
            if lv <= 2 and any(matches(text, h) for h in EVIDENCE_HEADINGS)]


def check_one_evidence_set(body, order):
    out = []
    blocks = evidence_blocks(order)
    shots = sum(1 for _, text, _ in blocks if matches(text, "screenshots"))
    runs = len(blocks) - shots
    if shots > 1 or runs > 1:
        out.append(f"Evidence set: {shots} Screenshots and {runs} Verification runs sections; keep ONE current set, "
                   f"an older set stays in the body's edit history ({ONE_SET_FIX} BODY.md)")
    videos = len(VIDEO.findall(prose_mask(body)))
    if videos > 1:
        out.append(f"Evidence set: {videos} videos in the body; keep the ONE current comparison video ({ONE_SET_FIX})")
    return out


def _logins(author):
    return {author} if isinstance(author, str) else set(author)


def evidence_comments(comments, author):
    """Comments by our agents (author: one login or several) that post evidence media, minimized ones included:
    [{id, databaseId, author, body, isMinimized}]. Evidence belongs in the body, so each one is folded in and deleted."""
    who = _logins(author)
    return [c for c in comments if c.get("author") in who
            and MEDIA.search(c.get("body") or "") and EVIDENCE_COMMENT.search((c.get("body") or "").lstrip())]


def check_evidence_comments(comments, author, body=""):
    """Evidence lives ONLY in the body's Screenshots / Verification runs sections, updated in place; a PR comment by our
    agents carrying evidence media fails, live or minimized (Simon, 15 Dec 2026: "there shouldn't be comments, they
    should be updated PR description images"; references/screenshot-review.md § One current evidence set)."""
    found = evidence_comments(comments, author)
    if not found:
        return []
    return [f"Evidence comments: {len(found)} PR comments by our agents carry evidence media; fold them into the body's "
            f"## Screenshots / ## Verification runs and delete them ({ONE_SET_FIX} --repo R --pr N --apply)"]


# references/screenshot-review.md § BEFORE is the PR's original base: the body records the base once as this marker
# (pr-evidence.py evidence-base), and every BEFORE sha the body names must be that commit, never a PR commit.
EVIDENCE_BASE = re.compile(r"<!--\s*evidence-base:\s*([0-9a-f]{7,40})\s*-->", re.I)
BEFORE_SHA = re.compile(r"\bBEFORE\b[^\n]*?\b((?=[0-9a-f]*\d)[0-9a-f]{7,40})\b")
BASE_FIX = "python3 ~/.agents/bin/pr-evidence.py evidence-base --repo R --pr N --apply"


def check_before_base(body, pr_commits=()):
    """FAIL rows for a BEFORE that is not the PR's recorded original base (Simon, 15 Dec 2026: "BEFORE must mean
    before this PR came about, not the previous iteration"): a BEFORE sha that is a commit of the PR branch, a
    BEFORE sha with no evidence-base marker, or one that differs from the marker."""
    shas = sorted({m.group(1).lower() for m in BEFORE_SHA.finditer(prose_mask(body))})
    marker = EVIDENCE_BASE.search(body or "")
    base = marker.group(1).lower() if marker else ""
    commits = [c.lower() for c in pr_commits or ()]
    is_pr = lambda sha: any(c.startswith(sha) or sha.startswith(c) for c in commits)
    rows = []
    if base and is_pr(base):
        rows.append(f"Evidence base: the recorded evidence-base {base[:12]} is a commit of this PR; record the base "
                    f"the PR was opened on ({BASE_FIX} --repin <base sha>)")
    for sha in shas:
        if is_pr(sha):
            rows.append(f"Evidence base: BEFORE {sha[:12]} is a commit of this PR, an earlier iteration; BEFORE is the "
                        f"base the PR was opened on, shot once and reused")
        elif not base:
            rows.append(f"Evidence base: BEFORE {sha[:12]} with no <!-- evidence-base: <sha> --> marker; record the "
                        f"PR's original base once ({BASE_FIX})")
        elif not (sha.startswith(base) or base.startswith(sha)):
            rows.append(f"Evidence base: BEFORE {sha[:12]} differs from the recorded evidence-base {base[:12]}; reuse "
                        f"the original BEFORE, re-pin only when main changed the captured surface")
    return rows


def failed_scenarios(*texts):
    """The rows for posted scenarios that FAILED, with or without media and whatever the table's other columns are: one
    for the change itself, one for a regression (kind AFFECTED or UNCHANGED). BLOCKED or empty is missing evidence."""
    names, broke = [], []
    for table in (t for text in texts if text for t in table_blocks(text)):
        columns = [c.strip().strip("*").lower() for c in table[0].strip().strip("|").split("|")]
        if "verdict" not in columns:
            continue
        for row in table[2:]:
            cells = [c.strip().strip("*") for c in re.split(r"(?<!\\)\|", row.strip().strip("|"))]
            if len(cells) == len(columns) and re.match(r"(?:FAIL|BROKEN)", cells[columns.index("verdict")], re.I):
                kind = cells[columns.index("kind")].upper() if "kind" in columns else ""
                (broke if kind in COMPARISON_ORDER[1:] else names).append(cells[0])
    return [Seen(f"Verification runs: {said}: {', '.join(found)[:200]}") for said, found in ((FOUND, names), (REGRESSED, broke)) if found]


def check_comparison_video(body, runs, head=None, order=(), carry=None):
    """The single comparison-video row; media playback itself is verified in the recording browser."""
    errors = []
    prefix = "Verification runs: "
    if runs is None:
        return [prefix + "visible change needs ONE comparison video and its written verdict table"]
    count = len(VIDEO.findall(prose_mask(body)))
    if count != 1 or not VIDEO.search(prose_mask(runs)):
        errors.append(prefix + f"need exactly one posted comparison video under this section, found {count}")
    required = ("Scenario", "Kind", "Steps", "Expected", "Observed", "Verdict", "Time")
    tables = [t for t in table_blocks(runs) if all(re.search(r"\b" + c + r"\b", t[0], re.I) for c in required)]
    if not tables or len(tables[0]) < 3:
        errors.append(prefix + "no written Scenario | Kind | Steps | Expected | Observed | Verdict | Time table")
    else:
        columns = [c.strip().lower() for c in tables[0][0].strip().strip("|").split("|")]
        kinds, times = [], []
        for row in tables[0][2:]:
            cells = [c.strip().strip("*") for c in re.split(r"(?<!\\)\|", row.strip().strip("|"))]
            if len(cells) != len(columns):
                errors.append(prefix + "malformed scenario row")
                continue
            values = dict(zip(columns, cells))
            if any(not values.get(c.lower()) for c in required):
                errors.append(prefix + "scenario row has an empty evidence cell")
            kind = values.get("kind")
            if kind not in COMPARISON_ORDER:
                errors.append(prefix + "scenario tag must be CHANGED, AFFECTED or UNCHANGED")
            else:
                kinds.append(COMPARISON_ORDER.index(kind))
            if values.get("verdict") != "PASS":
                errors.append(prefix + "scenario verdict is not PASS; resolve or disclose blocked evidence")
            if not re.fullmatch(r"\d{2,}:\d{2}(?:\.\d+)?", values.get("time", "")):
                errors.append(prefix + "scenario needs a chapter timestamp (mm:ss)")
            else:
                minutes, seconds = map(float, values["time"].split(":"))
                stamp = minutes * 60 + seconds
                if seconds >= 60 or (times and stamp <= times[-1]):
                    errors.append(prefix + "chapter timestamps must increase with seconds below 60")
                times.append(stamp)
        # A missing CHANGED row is the per-tag check's call below (a lock-in has no changed surface).
        if not kinds or kinds != sorted(kinds):
            errors.append(prefix + "order scenarios CHANGED, then AFFECTED, then UNCHANGED")
        for index, tag in enumerate(COMPARISON_ORDER):
            if index not in kinds and not re.search(r"Not covered[^\n]*\b" + tag + r"\b\s*:\s*\S+(?:\s+\S+){2,}", runs, re.I):
                errors.append(prefix + tag + " needs a scenario row or a reasoned Not covered exclusion")
    if not re.search(r"\bPlayback\W{0,3}:\**\s*PASS\b", runs):
        errors.append(prefix + "no Playback: PASS for the final uploaded player")
    playback = re.search(r"^\s*\**Playback\W{0,3}:\**[^\n]*", runs, re.M)
    proof = playback.group(0) if playback else ""
    for field in (r"browser\s+\S+\s+\d", r"control\s+PASS\b", r"currentTime\b",
                  r"sha256\s+[a-f0-9]{64}\b", r"base\s+[a-f0-9]{7,40}\b", r"head\s+[a-f0-9]{7,40}\b",
                  r"https://github\.com/user-attachments/assets/[^\s;]+"):
        if not re.search(field, proof, re.I):
            errors.append(prefix + "Playback needs browser/version, control PASS, advancing currentTime, sha256, base/head and uploaded URL")
            break
    if re.search(r"fill from (?:review|plan)|NOT VERIFIED", runs, re.I) or re.search(r"\bTODO:", runs):
        errors.append(prefix + "unfinished generated evidence placeholder")
    absent = [label for label in RUN_LABELS if label.lower() not in runs.replace("*", "").lower()]
    if absent:
        errors.append(prefix + "no " + ", ".join(absent) + " line")
    if head:
        errors += check_section_head(order, "Verification runs", head, carry)
    return errors


# references/testing-strategy.md § Price match on every payment walk: per cohort and price arm, the displayed
# price, the submitted amount and arm, and the provider's line item (unit_amount, coupon) agree.
PRICE_HEADING = re.compile(r"^#{2,6}\W*price match\b.*$", re.I | re.M)
PRICE_COLUMNS = (("cohort", r"cohort|arm|audience|account"), ("displayed", r"display|shown|paywall"),
                 ("submitted", r"submit|request|sent"), ("provider line item", r"line[- ]?item|unit_amount|provider|charged"))


def check_price_match(body, head=None, carry=None):
    """Missing-row strings for a deep or hotfix PR touching a payment path: a ### Price match table with a cohort,
    displayed, submitted and provider line-item column, one PASS row per cohort walked, or a reasoned
    does-not-apply (no price or charge on the changed path)."""
    hit = PRICE_HEADING.search(body or "")
    if not hit:
        return ["Price match: no ### Price match table (Cohort | Displayed | Submitted | Provider line item | "
                "Verdict) and no does-not-apply; a payment walk that never read the provider's line item proves no "
                "price (references/testing-strategy.md § Price match on every payment walk)"]
    rest = body[hit.end():]
    nxt = re.search(r"^#{1,6}\s", rest, re.M)
    text = rest[:nxt.start()] if nxt else rest
    if reasoned_na(text) and not has_table(text):
        return []
    rows = [ln for ln in text.splitlines() if ln.strip().startswith("|")]
    if len(rows) < 3:
        return ["Price match: the table has no row; give one per cohort and price arm the walk paid as"]
    header = rows[0].lower()
    absent = [name for name, pat in PRICE_COLUMNS if not re.search(pat, header)]
    if absent:
        return ["Price match: the table has no " + ", ".join(absent) + " column"]
    out = []
    body_rows = rows[2:]
    out += recorded("Price match: a row records a FAIL", any(re.search(r"\bFAIL", r) for r in body_rows),
                    any(last_verdict(c, head, carry, word=FAIL_WORD) == "FAIL" for r in body_rows for c in r.split("|")))
    if any(not re.search(r"\bPASS\b", r) for r in body_rows):
        out.append("Price match: a row has no PASS verdict")
    if any(len(re.findall(r"\d", r)) < 3 for r in body_rows):
        out.append("Price match: a row is missing an amount; each holds the displayed, submitted and line-item amounts")
    return out


# The lines a product PR holds for what its merge does (order of 24 Dec 2026): the money line, an after-deploy check,
# and a "no visible surface" line that the changed files bear out. All three read the diff's own text.
STYLE_FILE = re.compile(r"\.(?:css|scss|sass|less)$", re.I)
PAGE_FILE = re.compile(r"\.(?:html|hbs|handlebars|ejs|njk|liquid|pug|mjml|vue|svelte|strings|xcstrings|stringsdict|po|arb)$|"
                       r"(?:^|/)(?:locales?|i18n|translations?|ui-text)/|(?:^|/)res/values[^/]*/strings\.xml$", re.I)
ASSET_FILE = re.compile(r"\.(?:png|jpe?g|gif|webp|svg|mp4|webm|lottie)$", re.I)
UI_CODE = re.compile(r"\.(?:tsx|jsx|swift|kt)$")
SERVER_CODE = re.compile(r"\.(?:ts|js|mjs|cjs|py|go|rb|php|java)$")
# Files no person is shown anything from: fixtures, developer scripts, dot folders and tool settings.
NOBODY_SEES = re.compile(r"test[-_]?fixtures?|[._-]fixtures?\.|\.sqlcheck\.|(?:^|/)(?:scripts|tools)/|^\.[\w-]+/|\.(?:config|setup)\.[a-z]+$")
LITERAL = re.compile(r'"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'|`((?:[^`\\]|\\.)*)`')
LABEL_ATTR = re.compile(r'\b(?:label|title|placeholder|alt|aria-label)\s*[=:]\s*["\']([^"\']*[A-Za-z][^"\']*)["\']')
JSX_TEXT = re.compile(r"(?<![=\-])>\s*([^<>{}=;()]*[A-Za-z]{2}[^<>{}=;()]*?)\s*</")
BARE_TEXT = re.compile(r"^[A-Za-z$“\"'’][\w$'’“”,.!?:%+&/ -]*$")
CODE_LINE = re.compile(r"^(?:return|export|const|let|var|if|else|await|async|type|interface|case|default|public|private|"
                       r"protected|func|function|val|guard|for|while|new|yield|static|class|struct|enum|use)\b|"
                       r"\w\.\w|_|[a-z][A-Z]|\?\?|:\s*\w+,?$|,$")
UNSHOWN_LINE = re.compile(r"console\.|\blogger\b|\blog[A-Z]?\w*\(|\bprint\(|\bassert|\bthrow\b|Error\(|"
                          r"\b(?:SELECT|INSERT|UPDATE|DELETE|WHERE|CREATE|ALTER|FROM)\b|"
                          r"(?i:\bselect\b.*\b(?:from|case|when)\b|\binsert into\b|\bdelete from\b|\bupdate \w+ set\b)")
TWO_WORDS = re.compile(r"[A-Za-z]{2,}[’',.:!?]* +[A-Za-z0-9$]")
THREE_WORDS = re.compile(r"(?:[A-Za-z0-9$][\w'’.,:!?$%+-]* +){2,}[A-Za-z0-9$]")
DIRECTIVES = ("use client", "use server", "use strict")
COMMENT_LINE = re.compile(r'^(?://|/\*|\*(?!\S*\s*\{)|<!--|\{/\*|--\s|#\s|"""|import\s|from\s+\S+\s+import|export \* from)')


def changed_lines(patch):
    """(removed, added) lines of one unified patch, comments, imports and blank lines left out; a line only moved
    cancels itself."""
    removed, added = [], []
    for line in (patch or "").splitlines():
        if line[:1] in ("+", "-") and not line.startswith(("+++ ", "--- ")):
            text = " ".join(line[1:].split())
            if text and not COMMENT_LINE.match(text):
                (added if line[0] == "+" else removed).append(text)
    old, new = Counter(removed), Counter(added)
    return list((old - new).elements()), list((new - old).elements())


def seen_texts(path, line):
    """The words on one changed line that a person reads or sees."""
    if STYLE_FILE.search(path) or PAGE_FILE.search(path):
        return [line]
    ui = UI_CODE.search(path)
    if not ui and not SERVER_CODE.search(path) or UNSHOWN_LINE.search(line):
        return []
    out = LABEL_ATTR.findall(line) + (JSX_TEXT.findall(line) if ui else [])
    words = TWO_WORDS if ui else THREE_WORDS
    for found in LITERAL.finditer(line):
        text = next(g for g in found.groups() if g is not None)
        if words.search(text) and text not in DIRECTIVES:
            out.append(text)
    if not path.endswith(".py") and BARE_TEXT.match(line) and THREE_WORDS.search(line) and not CODE_LINE.search(line):
        out.append(line)
    return out


def person_files(patches):
    """patches without the files nobody is shown anything from (tests, docs, CI, fixtures, developer scripts)."""
    return {f: p for f, p in (patches or {}).items()
            if not (NOT_SERVED.search(f) or NATIVE_TEST.search(f) or CATCH_UP_PATH.search(f) or NOBODY_SEES.search(f))}


def seen_diff(patches):
    """(removed, added, where): counts of the texts the whole diff takes away and puts in, so text that only moved
    between lines or files cancels; where maps a text to one of its files."""
    removed, added, where = Counter(), Counter(), {}
    for f, patch in patches.items():
        for lines, into in zip(changed_lines(patch), (removed, added)):
            for line in lines:
                for text in seen_texts(f, line):
                    into[text] += 1
                    where.setdefault(text, f)
    return removed - added, added - removed, where


def shown_changes(patches):
    """[(file, text)] the diff changes in what a person reads or sees: templates, styles, copy, UI text,
    server-sent answers and picture files."""
    files = person_files(patches)
    out = [(f, "the file itself") for f, p in files.items()
           if ASSET_FILE.search(f) or (p is None and (STYLE_FILE.search(f) or PAGE_FILE.search(f)))]
    removed, added, where = seen_diff(files)
    return out + [(where[t], t) for t in list(added) + list(removed)]


# A PR that changes price, offer, paywall or upgrade: the payment path test or one of those words in the path, and
# the words and values of the diff. No product list of its own.
SELLING_PATH = re.compile(r"pricing|upgrade|offer(?![a-z])", re.I)
NOT_SOLD = re.compile(r"(?:^|/)(?:admin[\w-]*|design|privacy|terms|legal|ops)(?=/)|[/_-]admin(?=[/_.-])", re.I)
MONEY_WORDS = re.compile(r"\$ ?\d{1,3}(?:\.\d\d)?\s*(?:a|per|/)\s*(?:year|month|week|yr\b|mo\b)|pay[- ]?wall\b|"
                         r"\bfree trial\b|\b\d{1,2} ?% off\b|\$\d{1,3}\.\d\d\b", re.I)
UPGRADE_WORD = re.compile(r"\bupgrade\b", re.I)
MARKUP_LINE = re.compile(r"^<[A-Za-z/>]|\bclassName=|&& \(?<|\? \(?<")
PRICE_VALUE = re.compile(r"(?:price|amount|coupon|trial|renewal)\w*[\"']?\s*(?:[:=]|===?)\s*[\"']?(?:price_|\$?[1-9]\d{2,5}\b|"
                         r"\d{1,3}\.\d\d\b)|\btrial_(?:period_)?days\b\D{0,4}\d", re.I)


def money_change(patches):
    """(file, why) of the first change to price, offer, paywall or upgrade, or None. A test-only, docs-only or
    CI-only change is none; a copy fix on a selling page is one."""
    files = {f: p for f, p in person_files(patches).items()
             if not (NOT_SOLD.search(f) or monitoring_path(f) or MIGRATION_PATH.search(f))}
    selling = lambda f: PAYMENT_PATH.search(f) or SELLING_PATH.search(f)
    screen = lambda f: UI_CODE.search(f) or PAGE_FILE.search(f) or STYLE_FILE.search(f)
    removed, added, where = seen_diff(files)
    for text in list(added) + list(removed):
        if selling(where[text]) and screen(where[text]):
            return where[text], "a selling screen: " + text[:80]
    for f, patch in files.items():
        if patch is None and selling(f) and screen(f):
            return f, "a selling screen whose diff could not be read"
    # Markup of a selling screen, netted over the whole diff so an element moved to another file is no change.
    old, new, drawn = Counter(), Counter(), {}
    for f, patch in files.items():
        if selling(f) and f.endswith((".tsx", ".jsx")):
            for lines, into in zip(changed_lines(patch), (old, new)):
                for line in lines:
                    if MARKUP_LINE.search(line):
                        into[line] += 1
                        drawn.setdefault(line, f)
    for line in list(new - old) + list(old - new):
        return drawn[line], "what a selling screen draws: " + line[:80]
    old, new, said = Counter(), Counter(), {}
    for counts, into in ((removed, old), (added, new)):
        for text, n in counts.items():
            f = where[text]
            for word in MONEY_WORDS.findall(text) + (UPGRADE_WORD.findall(text) if screen(f) else []):
                word = " ".join(word.lower().split())
                into[word] += n
                said.setdefault(word, f)
    for word in list(new - old) + list(old - new):
        return said[word], "the words '" + word + "'"
    for f, patch in files.items():
        for line in sum(changed_lines(patch), []):
            if PRICE_VALUE.search(line):
                return f, "a price value: " + line[:80]
    return None


MONEY_LINE = re.compile(r"^[\s>*_-]*Money\s*:[\s*_]*(.+)$", re.M)
MONEY_READ = re.compile(r"^LTV:CAC\b([^;]+);\s*revenue per user\b([^;]+)$", re.I)
A_LINK = re.compile(r"https?://\S+|\]\([^)]*\)")
MONEY_NOT_YET = re.compile(r"^not yet,\s*because\s+(?:[^\s;]+\s+){1,}[^\s;]+\s*;\s*read on\s+"
                           r"(?:\d{4}-\d\d-\d\d|\d{1,2} [A-Z][a-z]{2,8}|[A-Z][a-z]{2,8} \d{1,2})\b(.*)$", re.I)
MONEY_FORMS = ("`Money: LTV:CAC <number, link>; revenue per user <number, link>`, or while it cannot be measured "
               "`Money: not yet, because <reason>; read on <date> (<the number it is meant to move>)`; never invent "
               "a number (KPIS.md 7; skill ship-pr § The Money line)")


def layout_only(patches):
    """Files whose only change is layout (spaces, line breaks, quotes, trailing commas): a formatter ran over a file the work never touched."""
    bare = lambda patch, sign: re.sub(r"[\s,;\"'`()]", "", "".join(x[1:] for x in patch.splitlines() if x.startswith(sign) and not x.startswith(sign * 3)))
    return sorted(f for f, p in (patches or {}).items() if p and bare(p, "-") and bare(p, "-") == bare(p, "+"))


def check_money(body, patches):
    """The money row: a PR that changes price, offer, paywall or upgrade holds one Money: line in one of two forms.
    The number a not-yet line is meant to move stands in its brackets, or is the PR's own Effect line."""
    found = money_change(patches)
    if not found:
        return []
    from pr_status import effect_of
    text = prose_mask(body, strip_inline=False)
    lines = [line.strip().strip("*_ ") for line in MONEY_LINE.findall(text)]
    for line in lines:
        later = MONEY_NOT_YET.match(line)
        read = MONEY_READ.match(line)
        # Each of the two holds a number of its own, outside its link, and the link it was read from.
        if read and all(A_LINK.search(part) and re.search(r"\d", A_LINK.sub("", part)) for part in read.groups()):
            return []
        if later and (re.search(r"\([^)]*[A-Za-z]{3}[^)]*\)", later.group(1))
                                                 or effect_of(body) is not None):
            return []
    what = "the 'Money:' line is neither form" if lines else "no 'Money:' line"
    return [f"Money: the diff changes price, offer, paywall or upgrade ({found[0]}: {found[1]}) and the body has "
            f"{what}: write {MONEY_FORMS}"]


# What runs after the deploy: the Smoke line obligations.py reads, a frozen acceptance plan, or a written reason.
NO_SMOKE = re.compile(r"^(?:[\s>*+\-]|\d+[.)])*No smoke\b[\s*_]*:[\s*_]*(?:\S+\s+){3,}\S+", re.I | re.M)


def check_after_deploy(body, changed):
    """A PR with a runtime effect names, before the merge, what is checked after its deploy, or why nothing is."""
    import obligations
    if not any(not CATCH_UP_PATH.search(f) and not NOT_SERVED.search(f) and not obligations.AGENT_CONFIG.match(f)
               for f in changed or ()):
        return []
    deploy = sections(body)[0].get("Deploy TLDR") or ""
    armed = [line for line in obligations.tldr_smokes(body)
             if len(line.split()) >= 4 and not re.match(r"smoke\W*(?:none|n/?a|not?)\b", line, re.I)]
    if armed or NO_SMOKE.search(deploy) or re.search(r"^Acceptance plan:\s*\S", body, re.M):
        return []
    return ["After-deploy check: no check is armed: give the Deploy TLDR a 'Smoke: <what is read on production and "
            "what it must show>' step, or 'No smoke: <why nothing can be read>' (skill ship-pr § The Money line)"]


FALSE_SURFACE = "the no-visible-surface line is false"
NOT_SHOWN = re.compile(r"Not shown to anyone\s*:\s*`?([^\s`(]+)`?\s*\(([^)\s]+(?:\s+[^)\s]+){2,})\)", re.I)


def check_surface_claim(body, patches):
    """A 'no visible surface' or does-not-apply line under Screenshots or Verification runs, with no picture posted,
    is checked against the diff. A server string that reaches nobody is named: 'Not shown to anyone: <file>
    (<where it goes>)'; a template, style, copy or UI file cannot be named away."""
    found = sections(body)[0]
    claims = []
    for name in ("Screenshots", "Verification runs"):
        text = prose_mask(found.get(name) or "", strip_inline=False)
        if re.search(r"<img\s|<video\s|!\[[^\]]*\]\(|user-attachments/assets/", text, re.I):
            return []
        if NO_SURFACE.search(text) or reasoned_na(text):
            claims.append(name)
    if not claims:
        return []
    unsent = [m.group(1) for m in NOT_SHOWN.finditer(body or "")]
    shown = [(f, t) for f, t in shown_changes(patches)
             if not (SERVER_CODE.search(f) and not PAGE_FILE.search(f)
                     and any(f == n or f.endswith("/" + n) for n in unsent))]
    if not shown:
        return []
    files = list(dict.fromkeys(f for f, _ in shown))
    return [f"{claims[0]}: {FALSE_SURFACE}: the diff changes what a person reads or sees in {', '.join(files[:3])}"
            + (f" and {len(files) - 3} more files" if len(files) > 3 else "")
            + f" ('{shown[0][1][:80]}'); capture it (references/screenshot-review.md § Visible surfaces). A server "
              "string that reaches nobody: 'Not shown to anyone: <file> (<where it goes>)'"]


def check_fails_without(matrix):
    """Missing-row strings when a Standard or Deep matrix's COVERED rows do not show their test failing."""
    cells = lambda row: [c.strip() for c in row.strip().strip("|").split("|")]
    out = []
    for block in table_blocks(matrix):
        body = [r for r in block[2:] if COVERED_ROW.search(r)]
        if not body:
            continue
        header = cells(block[0])
        column = next((i for i, c in enumerate(header) if FAILS_COLUMN.search(c)), None)
        if column is None:
            out.append("Test matrix: the results table has no 'Fails without the change' column "
                       "(references/testing-strategy.md § Prove each test fails without the change)")
            continue
        empty = [r for r in body if len(cells(r)) <= column or cells(r)[column] in ("", "-", "–", "—")]
        if empty:
            out.append(f"Test matrix: {len(empty)} COVERED row(s) with an empty 'Fails without the change' cell; "
                       "write 'base fails', 'mutant <break>: FAILED' or 'n/a: <why>'")
        if any(len(cells(r)) > column and SURVIVED.search(cells(r)[column]) for r in body):
            out.append(Unproven("Test matrix: a mutant survived (its test passed with the code broken); strengthen the "
                            "test until the mutant fails and mark the row GAP until then"))
    return out


def is_light(matrix, changed=(), sensitive=True):
    """Whether the Test matrix's first named tier is light, it names no deep tier, and no changed file is
    native app code or a payment or entitlement path (those hold a Deep trigger, so a Light label on them
    keeps every row)."""
    if matrix is None or DEEP_TIER.search(matrix):
        return False
    named = TIER_NAMED.search(matrix)
    return bool(named and LIGHT_TIER.fullmatch(named.group(0))) and not walk_trigger(changed or ()) and not (sensitive and any(
        deep_path(f) for f in changed or () if not NOT_SERVED.search(f) and not NATIVE_TEST.search(f)))


def is_hotfix(matrix):
    """Whether the Test matrix's first named tier is hotfix and it names no deep tier."""
    if matrix is None or DEEP_TIER.search(matrix):
        return False
    named = TIER_NAMED.search(matrix)
    return bool(named and HOTFIX_TIER.fullmatch(named.group(0)))


def labelled(text, label):
    """Whether text holds a `label:` line with three or more words after the colon."""
    return re.search(r"(?:^|\n)[\s*_>-]*" + re.escape(label) + r"\W{0,3}:\**\s*\S+(?:[ \t]+\S+){2,}",
                     text or "", re.I) is not None


def check_hotfix(found, changed):
    """Missing-row strings for a Hotfix PR (references/testing-strategy.md § Hotfix tier)."""
    out = []
    served = [f for f in changed if not NOT_SERVED.search(f) and not NATIVE_TEST.search(f)]
    if len(served) > HOTFIX_MAX_FILES:
        out.append(f"Test matrix: the hotfix tier fits {HOTFIX_MAX_FILES} product file and this PR changes "
                   f"{len(served)} ({', '.join(served[:5])}); size it light, standard or deep")
    moved = [f for f in changed if MIGRATION_PATH.search(f)]
    if moved:
        out.append("Test matrix: the hotfix tier holds no migration, schema or SQL file; this PR changes "
                   + ", ".join(moved[:5]) + "; size it at its Deep trigger")
    matrix, deploy = found.get("Test matrix"), found.get("Deploy TLDR")
    absent = [label for label in HOTFIX_MATRIX_LINES if not labelled(matrix, label)]
    if absent:
        out.append("Test matrix: a hotfix PR has no " + ", ".join(f"'{a}:'" for a in absent) + " line")
    mainstream = re.search(r"mainstream practice\W{0,3}:([^\n]*)", matrix or "", re.I)
    if mainstream and not LINK.search(mainstream.group(1)) and not re.search(r"\bdeparts?\b", mainstream.group(1), re.I):
        out.append("Test matrix: the hotfix 'Mainstream practice:' line has no primary-source link and no "
                   "'departs: <why>'")
    if deploy is not None:
        absent = [label for label in HOTFIX_DEPLOY_LINES if not re.search(re.escape(label) + r"\W{0,3}:", deploy, re.I)]
        if absent:
            out.append("Deploy TLDR: a hotfix PR's steps carry no " + ", ".join(f"'{a}:'" for a in absent) + " line")
    return out


def check_matrix_head(order, head, carry=None):
    """Missing-row strings when the Test matrix heading does not name the PR's current head sha, unless carry(named)
    says the evidence carries to it (evidence_carries)."""
    title = next((text for _, text, _ in order if matches(text, SECTIONS["Test matrix"])), "")
    named = HEAD_NAMED.search(title)
    if not named:
        return [f"Test matrix: the heading names no head sha; write '## Test matrix (head {head[:9]})'"]
    if not head.lower().startswith(named.group(1).lower()) and not (carry and carry(named.group(1))):
        return [f"Test matrix: the heading names head {named.group(1)} but the PR head is {head[:9]}; "
                "rewrite the body from the current diff and re-shoot (/sk:ship-pr § Rewrite the body "
                "when the PR changes)"]
    return []


def check_section_head(order, row, head, carry=None):
    """Missing-row strings when a section heading does not name the PR's current head sha, unless carry(named) says
    the evidence carries to it (evidence_carries)."""
    title = next((text for _, text, _ in order if matches(text, SECTIONS[row])), "")
    named = HEAD_NAMED.search(title)
    if not named:
        return [f"{row}: the heading names no head sha; write '## {SECTIONS[row]} (head {head[:9]})'"]
    if not head.lower().startswith(named.group(1).lower()) and not (carry and carry(named.group(1))):
        return [f"{row}: the heading names head {named.group(1)} but the PR head is {head[:9]}; re-measure "
                "every board on the current head and rewrite the section"]
    return []


def check_design_match(text, boards=(), claimed=False):
    """Missing-row strings for the Design match section.

    boards: board names the session recorded (intent-ledger.sh design note); each needs a PASS row.
    claimed: the body says it implements a design, so the section is owed even with no board named.
    """
    if text is None:
        return [no_heading("Design match")] if boards or claimed else []
    if reasoned_na(text) and not table_blocks(text):
        return ["Design match: a does-not-apply line, but the session recorded design boards: "
                + ", ".join(boards)] if boards else []
    cells = lambda row: [c.strip() for c in row.strip().strip("|").split("|")]
    out = []
    block = next((b for b in table_blocks(text)
                  if all(any(col.lower() in h.lower() for h in cells(b[0])) for col in DESIGN_COLUMNS)), None)
    if block is None:
        return ["Design match: no | " + " | ".join(DESIGN_COLUMNS) + " | table (one row per board and state)"]
    header = cells(block[0])
    col = {name: next(i for i, h in enumerate(header) if name.lower() in h.lower()) for name in DESIGN_COLUMNS}
    excepted = next((i for i, h in enumerate(header) if "except" in h.lower()), None)
    data = [cells(r) for r in block[2:]]
    if not data:
        out.append("Design match: the table has no board rows")
    owed = 0
    for r in data:
        get = lambda name: r[col[name]] if len(r) > col[name] else ""
        board = get("Board") or "?"
        if not re.search(r"\bPASS\b", get("Verdict")) or re.search(r"\bFAIL", get("Verdict")):
            out.append((Seen if re.search(r"\bFAIL", get("Verdict")) else str)(
                f"Design match: {board} is not PASS; loop fix, re-render, re-measure until it is"))
        nonzero = [n for n in DESIGN_ZERO if get(n).strip("* ") != "0"]
        if nonzero:
            out.append((Seen if any(get(n).strip("* ").isdigit() for n in nonzero) else str)(
                f"Design match: {board} has non-zero or blank " + ", ".join(nonzero) + " rows"))
        if ".report.md" not in get("Report"):
            out.append(f"Design match: {board} names no .report.md measurement report")
        if excepted is not None and len(r) > excepted and r[excepted].strip("* ").isdigit():
            owed += int(r[excepted].strip("* "))
    named = " ".join(r[col["Board"]] for r in data if len(r) > col["Board"]).lower()
    unrowed = [b for b in boards if b.lower() not in named]
    if unrowed:
        out.append("Design match: no row for recorded board(s) " + ", ".join(unrowed))
    causes = [m.group(1).strip().lower() for m in CAUSE_LINE.finditer(text)]
    bad = [c for c in causes if not any(c.startswith(k) for k in DESIGN_CAUSES)]
    if bad:
        out.append("Design match: exception cause(s) " + ", ".join(bad) + " are not one of "
                   + ", ".join(DESIGN_CAUSES))
    if len(causes) < owed:
        out.append(f"Design match: {owed} excepted row(s) but {len(causes)} 'cause:' line(s); name each "
                   "exception's spec id, cause and evidence")
    return out


def check_parity(text, claimed=False):
    """Missing-row strings for the Parity section (references/planning-and-tracking.md § Port parity).

    claimed: the title or brief names a port, so the section is owed; a posted section is checked either way.
    """
    if text is None:
        return [no_heading("Parity")] if claimed else []
    cells = lambda row: [c.strip() for c in row.strip().strip("|").split("|")]
    block = next((b for b in table_blocks(text)
                  if all(any(col.lower() in h.lower() for h in cells(b[0])) for col in PARITY_COLUMNS)), None)
    if block is None:
        return ["Parity: no | " + " | ".join(PARITY_COLUMNS) + " | table (one row per source state)"]
    header = cells(block[0])
    col = {name: next(i for i, h in enumerate(header) if name.lower() in h.lower()) for name in PARITY_COLUMNS}
    data = [cells(r) for r in block[2:]]
    out = [] if data else ["Parity: the table has no state rows"]
    cant_at = CANT_HEADING.search(text)
    cant = text[cant_at.end():] if cant_at else ""
    for r in data:
        get = lambda name: r[col[name]] if len(r) > col[name] else ""
        state = get("State") or "?"
        if PARITY_EMPTY.match(get("Test")):
            out.append(f"Parity: {state} has no test driving that state on the port")
        for side in ("Source", "Port"):
            if PARITY_EMPTY.match(get(side)):
                out.append(f"Parity: {state} names no {side} file:line")
        verdict = get("Verdict")
        if PARITY_CANT.match(verdict):
            key = re.sub(r"[*`_]", "", state).strip().lower()
            line = next((ln for ln in cant.splitlines() if key and key in re.sub(r"[*`_]", "", ln).lower()), "")
            if not re.search(r"https?://", line):
                out.append(f"Parity: {state} is CANT with no '### Can't match, why' line naming it and a policy link")
        elif not PARITY_MATCH.match(verdict):
            out.append((Seen if verdict else str)(
                f"Parity: {state} verdict '{verdict}' is an unexplained gap; build the source's behaviour "
                "(MATCH) or list it under '### Can't match, why' with a policy link (CANT)"))
    return out


# One existing policy source, loaded once for this bounded gate run.
DEEP_RECEIPT_PATH = re.search(r"^DEEP_PATH_RE='([^']+)'",
                             (HERE.parent / "hooks/intent-ledger.sh").read_text(), re.M).group(1)

DEEP_FALSE_PATTERN = re.search(r"^DEEP_FALSE_WORDS='([^']+)'", (HERE.parent/"hooks/intent-ledger.sh").read_text(), re.M).group(1)

def true_words(path):
    """A path without the explicitly named false words (an author is no auth); every other substring stays."""
    norm = re.sub(r"([a-z0-9])([A-Z])", "\\1\1\\2", path)
    norm = re.sub(r"(?<![a-z0-9])(?:"+DEEP_FALSE_PATTERN+r")(?![a-z0-9])", '_', norm, flags=re.I)
    return norm.replace("\1", "")  # the border marks go: webHook.ts still counts


def deep_path(path):
    return bool(re.search(DEEP_RECEIPT_PATH, true_words(path), re.I))


# The words that make a file one of money, access or data. A whole word of its path counts, or two side by side: payouts/x.ts and
# signIn.ts do, authors.ts and capricorn.ts do not.
VALUE_WORDS = frozenset("""pay pays paid payer payers payment payments payout payouts paywall paywalls prepaid repay repayment paypal checkout
checkouts billing bill bills invoice invoices invoicing price prices priced pricing coupon coupons discount discounts promocode refund refunds
refunded charge charges charged chargeback chargebacks stripe revenuecat storekit iap purchase purchases purchased subscription subscriptions
subscriber subscribers subscribe unsubscribe entitlement entitlements credit credits wallet wallets ledger ledgers payroll
auth authn authz oauth oauth2 authenticate authenticated authentication authenticator authorize authorized authorization login logins logout
signin signout sso mfa otp jwt password passwords credential credentials secret secrets permission permissions policy policies role roles rbac
acl rls tenant tenants allowlist denylist whitelist middleware admin impersonate webhook webhooks
cart carts total totals tax taxes fee fees balance balances
authsession accesscontrol rowlevelsecurity userpermissions adminpanel deleteaccount accountdelete accountdeletion
migration migrations backfill backfills reprocess resync reindex reimport bulkimport bulkupdate bulksync""".split())
VALUE_START = re.compile(r"(?:payment|stripe|checkout)[a-z]{3}")  # paymentintent, stripeclient
OTHER_SENSE = {"privacypolicy": "policy", "cookiepolicy": "policy", "photocredits": "credits", "ariarole": "role"}
VIEW_WORDS = frozenset(("role", "policy", "credit", "charge"))  # alone in the name of a view they are mostly something else
VALUE_FOLDER = re.compile(r"(?:^|/)(?:orders|guards)/|(?:^|/)accounts?/delet|(?:^|/)crypto/keys?\b"
                          r"|(?:bank|payout)s?[-_/. ]?transfers?(?![a-z])|transfers?[-_/. ]?(?:bank|payout)", re.I)  # alone, a transfer is mostly one of points
DATA_FILE = re.compile(r"\.(?:sql|prisma|rules)$|(?:^|/)db/|(?:^|/)schema\.(?!json|ya?ml)[a-z]+$|(?:^|/)\.env(?:\.(?!example|sample|template)[\w.-]+)?$", re.I)
# Pictures, films, sounds, fonts, styles, articles and translated texts run nothing, whatever folder they lie in; a program among the texts does.
NO_CODE = re.compile(r"\.(?:css|scss|sass|less|png|jpe?g|gif|webp|avif|ico|svg|mp4|mov|webm|mp3|wav|m4a|lottie|woff2?|ttf|otf|pdf|txt|mdx|vtt|srt|strings"
                     r"|xcstrings|stringsdict|po|arb)$|(?:^|/)(?:locales?|i18n|l10n|translations?|ui-text)/(?!.*\.(?:[cm]?[jt]sx?|vue|svelte|py|rb|php|go|rs|java|kt|swift|dart|sh)$)|(?:^|/)res/values[^/]*/strings\.xml$", re.I)


def value_words(path):
    """The words of money, access and data in a path. A folder like admin-site names a whole app, so "admin" counts there only alone."""
    out, parts = set(), path.split("/")
    for i, part in enumerate(parts):
        words = [w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+\d*|\d+", part)]
        pairs = {a + b for a, b in zip(words, words[1:])} | {a + b + c for a, b, c in zip(words, words[1:], words[2:])}
        hit = (set(words) | pairs) & VALUE_WORDS | {w for w in words if VALUE_START.match(w)}
        hit -= {word for pair, word in OTHER_SENSE.items() if pair in pairs}
        out |= hit - {"admin"} if i < len(parts) - 1 and len(words) > 1 else hit
    return set() if path.lower().endswith(".tsx") and out <= VIEW_WORDS else out


def value_files(changed):
    """The changed runtime files that touch money, access or data."""
    return [name for name in changed or () if not NOT_SERVED.search(name) and not NATIVE_TEST.search(name) and not NO_CODE.search(name)
            and (DATA_FILE.search(name) or VALUE_FOLDER.search(name) or value_words(name))]


def monitoring_path(path):
    return bool(re.search(r"(^|/)(sre-agent|monitoring|monitors|alerts)([/_.-]|$)", path, re.I))


# Existing publication receipts determine which PR generations require the new result format.
REVIEW_RESULT_SCHEMA = 1
PHONES_LINE_SCHEMA = 1   # the small-phones line (25 Dec 2026)
GATE_LINES_SCHEMA = 1   # the Money line, the after-deploy check and the checked no-surface line (24 Dec 2026)


def new_line_row(row):
    """A row of the lines added on 24 Dec 2026: binding for PRs opened after their landing, a note for older ones."""
    return row.startswith(("Money:", "After-deploy check:")) or FALSE_SURFACE in row


def result_required(created_at, marker=None, path="bin/pr-landing-gate.py", epoch=None):
    import obligations
    from datetime import datetime
    try:
        marker = marker or ("REVIEW_RESULT_SCHEMA" + " = " + str(REVIEW_RESULT_SCHEMA))
        published = obligations.product_rollout_epoch(marker=marker, path=path, allow_fetch=True) if epoch is None else epoch
        opened = datetime.fromisoformat(str(created_at).replace('Z','+00:00')).timestamp()
        return opened >= published
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return True  # An unknown publication or PR date never invents grandfathering.


def result_rollout(missing, created_at, review_epoch=None, completion_epoch=None, lines_epoch=None):
    """Existing PRs receive actionable notes for new formats, while all earlier checks stay binding."""
    review = result_required(created_at, epoch=review_epoch)
    completion = result_required(created_at, 'STAGE_RESULT_SCHEMA=1', 'hooks/intent-ledger.sh', completion_epoch)
    lines = (not any(map(new_line_row, missing))
             or result_required(created_at, 'GATE_LINES_SCHEMA' + ' = 1', epoch=lines_epoch))
    phones = (not any(r.startswith('Small phones:') for r in missing)
              or result_required(created_at, 'PHONES_LINE_SCHEMA' + ' = 1', epoch=lines_epoch))
    kept, notes = [], []
    for row in missing:
        new_review = row.startswith('Review:') and not row.startswith('Review: open blocking result')
        new_matrix = row.startswith('Test matrix: fixed form:')
        (notes if (new_review and not review) or (new_matrix and not completion) or (new_line_row(row) and not lines)
         or (row.startswith('Small phones:') and not phones)
         else kept).append(row)
    return kept, notes


# A count of review rounds, no finding: his merge order covers it once every reader's last word on this head is SHIP
# (evidence_waiver; 24 Dec 2026: a third pass that only brought the missing second provider's SHIP held an ordered PR).
ROUNDS_OVER = 'Review: exceeded one full round plus two follow-up rounds; retain the open verdict'


def check_review(text, head=None, carry=None, dual=False):
    """A blocking finding survives until its same reader completes a valid current recheck."""
    canonical = re.compile(r"^(Claude|OpenAI|Codex) reader: ([A-Za-z0-9_.-]+) head ([0-9a-f]{7,40}): "
                           r"(SHIP|FIX|FAIL|BLOCKED|SKIPPED|TIMEOUT|EMPTY)(?:; output: (.*?))?"
                           r"(?:; delta: ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40}))?$", re.I)
    visible = prose_mask(text or '', strip_inline=False)
    readers, blocked, malformed, older = {}, {}, {}, {}
    def provider(name):
        return 'Claude' if name.lower() == 'claude' else 'OpenAI'
    def output_ok(value):
        value = (value or '').strip()
        return bool(value and not re.search(r"[<>]", value) and not re.fullmatch(r"timed? out|timeout|skipped|empty", value, re.I)
                    and value.lower() not in ('none','-','n/a','path','report path','saved report path','output path'))
    lines = []
    for raw in visible.splitlines():
        line = re.sub(r"^[\s> |+*\-\d.)]*(?:\[[ xX]\]\s*)?", '', raw.strip())
        line = line.replace('**','').replace('`','').strip('*')
        if line.startswith(('*','_')) and line.endswith(line[0]): line=line[1:-1]
        line = re.sub(r"(?<!\w)_+(?=(?:Claude|OpenAI|Codex)\b)|(?<=:)_+(?=\s)", '', line)
        line = re.sub(r"(?<!\w)_+(SHIP|FIX|FAIL|BLOCKED|SKIPPED|TIMEOUT|EMPTY)_+(?!\w)", r"\1", line, flags=re.I).strip(' |')
        line = re.sub(r"\s+", ' ', line)
        lines.append(line)
        if not re.match(r"^(Claude|OpenAI|Codex) reader:", line, re.I):
            continue
        prefix = re.match(r"^(Claude|OpenAI|Codex) reader:\s*(\S+)?",line,re.I)
        key = (provider(prefix[1]), prefix[2] or '<missing>')
        match = canonical.fullmatch(line)
        if not match:
            malformed[key]="Review: malformed reader line; write '<provider> reader: <id> head <sha>: SHIP; output: <report path>': "+line
            if re.search(r"\b(FIX|FAIL|BLOCKED)\b",line,re.I):blocked[key]=True
            continue
        who, reader, named, verdict, output, delta_from, delta_to = match.groups()
        key = (provider(who),reader)
        current = not head or head.lower().startswith(named.lower()) or bool(
            delta_from and (delta_from.lower().startswith(named.lower()) or named.lower().startswith(delta_from.lower())) and head.lower().startswith(delta_to.lower())
            and carry and carry(named.lower()))
        verdict = verdict.upper()
        good = bool(verdict == 'SHIP' and current and output_ok(output))
        readers[key] = good
        if verdict in ('FIX','FAIL','BLOCKED'):
            blocked[key] = True  # Old-head findings still need the same reader's completed recheck.
        elif good:
            blocked[key] = False
        if good or verdict in ('FIX','FAIL','BLOCKED'):
            malformed.pop(key,None)
        elif not output_ok(output):
            malformed[key]='Review: missing nonempty output path for '+key[0]+' reader: '+reader
        elif not current:
            older[key]=(f'Review: {key[0]} reader: {reader} read the older head {named}; end its line with '
                        f'"; delta: {named}..{head}" once what changed since was read')
    open_readers = [p+' reader: '+reader for (p,reader),bad in blocked.items() if bad]
    if open_readers:
        return [Seen('Review: open blocking result from '+', '.join(open_readers))] + list(malformed.values())
    if malformed:
        return list(malformed.values())
    visible = '\n'.join(lines)
    over = []
    round_lines = [line for line in lines if line.startswith('Review rounds:')]
    if round_lines:
        rounds = re.fullmatch(r"Review rounds: full=(\d+)\s*,?\s*delta=(\d+)", round_lines[-1])
        if not rounds or int(rounds[1]) != 1 or int(rounds[2]) > 2:
            over = [ROUNDS_OVER]
    verdicts = {p:any(ok for (who,_),ok in readers.items() if who==p) for p in ('Claude','OpenAI')}
    missing = [p for p in verdicts if not verdicts[p]] if dual else [] if any(verdicts.values()) else ['reviewer']
    fallback = re.search(r"^one-provider: (Claude|OpenAI|Codex) unavailable \((.+)\)\s*$", visible, re.I|re.M)
    if fallback and len(missing)==1 and missing[0]==provider(fallback[1]) and fallback[2].strip():
        other = 'OpenAI' if missing[0]=='Claude' else 'Claude'
        if sum(ok for (p,_),ok in readers.items() if p==other)>=2:
            missing=[]
    # An older line counts only where it is all its provider has: a finished earlier round beside a current one asks for nothing.
    return over if not missing else over + [said for (p,_),said in older.items() if p in missing or not dual] + ["Review: missing completed line for "+', '.join(missing)+
        "; write '<provider> reader: <id> head <sha>: SHIP; output: <report path>'; timed-out, empty, skipped and stale reviews remain missing"]


# A tier that skips the matrix owes no results; one that shows results has them read.
RESULT_FORM = re.compile(r"^\W*Matrix:|^\s*\|.*\bVerdict\b", re.M)
PRICE_TABLE = re.compile(r"^#{3,6}\W*Price match\b.*?(?=^#{1,6}\s|\Z)", re.M | re.S | re.I)


def check_matrix_gaps(matrix):
    """Only the fixed summary and the exact Verdict/Owner columns are result data."""
    form = 'Matrix: covered=5 gap=0 needs-driving=1 skipped=2; table: | Case | Verdict | Owner | Fails without the change | Evidence |'
    clean = lambda cell: cell.replace('**','').replace('`','').strip()
    results = PRICE_TABLE.sub('', prose_mask(matrix, False))  # its Verdict column has its own rule, check_price_match
    lines = [clean(re.sub(r"^\s*(?:[-*+] |\d+[.)] )", '', line)) for line in results.splitlines()]
    summaries = [line for line in lines if line.startswith('Matrix:')]
    match = re.fullmatch(r'Matrix: covered=(\d+) gap=(\d+) needs-driving=(\d+) skipped=(\d+)', summaries[0]) if len(summaries)==1 else None
    expected = list(map(int,match.groups())) if match else None
    counts = dict.fromkeys(('COVERED','GAP','NEEDS-DRIVING','SKIPPED'),0)
    header, tables, bad = None, 0, not bool(match)
    for index,line in enumerate(lines):
        if not line.startswith('|'): header=None; continue
        cells = [clean(c.replace(r"\|", '|')) for c in re.split(r'(?<!\\)\|', line.strip('|'))]
        if all(re.fullmatch(r':?-+:?',c) for c in cells): continue
        if 'Verdict' in cells:
            tables+=1; header=cells; bad |= cells.count('Verdict')!=1
            bad |= index+1==len(lines) or not re.fullmatch(r'\|(?:\s*:?-+:?\s*\|)+',lines[index+1])
            continue
        if header is None: continue
        verdict = cells[header.index('Verdict')] if len(cells)==len(header) else ''
        if verdict not in counts: bad=True; continue
        counts[verdict]+=1
        if verdict=='SKIPPED':
            bad |= 'Evidence' not in header or not any(c.isalpha() for c in cells[header.index('Evidence')])
        if verdict=='NEEDS-DRIVING':
            owner = cells[header.index('Owner')] if 'Owner' in header else ''
            bad |= not any(c.isalpha() for c in owner) or bool(re.match(
                r'^(?:none|unknown|tbd|tbc|todo|unassigned|pending|n/a|nobody|no one|someone|not assigned|not yet|later|to be decided|no owner)\b', owner, re.I))
    bad |= tables!=1 or counts['GAP']!=0 or list(counts.values())!=expected
    return ['Test matrix: fixed form: missing, doubled, invalid or mismatched results; copy '+form] if bad else []


def check_body(body, body_html, unresolved, modified=(), installed=False, head=None, native=False, changed=(),
               design_boards=(), carry=None, title="", brief="", sensitive=True, review_carry=None, patches=None):
    """Return one 'row: what is missing' string per failing landing-gate row.

    native: the repo ships a native app, so the Deploy TLDR carries the app build line (on a Light PR,
    only when installed is true).

    changed: every file the PR changes; on a deep PR, native app code or a payment or entitlement path
    in it makes the Real-environment walk name a real-client walk (walk_trigger).

    head: the PR's current head sha. When given, the Test matrix heading must name it
    ("## Test matrix (head <sha>)"), so a body written for an earlier head fails.

    design_boards: board names the session's design note recorded; each needs a PASS Design match row.

    carry: carry(named_sha) is True when evidence written for that earlier head still holds at the head
    (evidence_carries: Simon ordered the PR merged and every later commit is catch-up only).

    title, brief: the PR title and any ticket or brief text; naming a port there owes the Parity section.

    patches: {changed file: its unified patch, or None when GitHub gives none}. The Money line and the
    no-visible-surface line are judged from it; without it neither is judged.
    """
    missing = rendered_table_problems(body, body_html)
    found, order = sections(body)
    heads = [text for _, text, _ in order]
    matrix = found.get("Test matrix")
    light = is_light(matrix, changed, sensitive=sensitive)
    hotfix = is_hotfix(matrix)
    trigger = walk_trigger(changed or ())
    paid = any(PAYMENT_PATH.search(f) for f in changed or () if not NOT_SERVED.search(f) and not NATIVE_TEST.search(f))

    tldr = found.get("TLDR")
    tldr_first = bool(heads) and matches(heads[0], SECTIONS["TLDR"])
    if not tldr_first:
        missing.append(f"TLDR: the body's first heading is not a TLDR heading (needs: {NEEDS['TLDR']})")
    else:
        if not TLDR_HEADER.search(tldr) or not has_table(tldr):
            missing.append("TLDR: no | Change | Before | After | Why | table (Why is the last column)")
        if not re.search(r"^\s*\*\*Do:\*\*", tldr, re.M):
            missing.append("TLDR: no **Do:** line")
    if "Deploy TLDR" not in found:
        missing.append(no_heading("Deploy TLDR"))
    elif tldr_first and not matches(next((t for lv, t, _ in order[1:] if lv <= order[0][0]), ""),
                                    SECTIONS["Deploy TLDR"]):
        missing.append("Deploy TLDR: it is not the next heading after the TLDR")
    if native and (installed or not light) and "Deploy TLDR" in found and not APP_BUILD.search(found["Deploy TLDR"]):
        missing.append(APP_BUILD_MSG)
    second = SECOND_APPROVAL.search(found.get("Deploy TLDR") or "")
    if second:
        missing.append(SECOND_APPROVAL_MSG.format(second.group(0)))
    missing.extend(check_ship_live(found.get("Deploy TLDR") or ""))
    for row in ("User journey", "System journey"):
        if row not in found:
            missing.append(no_heading(row))

    if matrix is None:
        missing.append(no_heading("Test matrix") + "; a summary row elsewhere does not count")
    else:
        if not TIER_NAMED.search(matrix):
            missing.append("Test matrix: no tier named (hotfix, light, standard or deep, with its trigger)")
        if not TIER_SKIP.search(matrix) and (not sensitive or light):
            absent = [label for label in MATRIX_COUNTS if not count_of(matrix, label)]
            if absent:
                missing.append("Test matrix: no count for " + ", ".join(absent))
            if not has_table(matrix):
                missing.append("Test matrix: no results table")
        if not light and (not TIER_SKIP.search(matrix) or RESULT_FORM.search(PRICE_TABLE.sub('', matrix))):
            missing += check_matrix_gaps(matrix)
        walk = WALK.findall(matrix)
        if not walk:
            if not light and not (hotfix and not trigger):
                missing.append("Test matrix: no Real-environment walk line")
        elif any(re.search(r"\bFAIL", w) for w in walk):
            missing += recorded("Test matrix: the Real-environment walk records a FAIL", True,
                                any(last_verdict(w, head, carry, word=FAIL_WORD) == "FAIL" for w in walk))
        elif not any(re.search(r"\bPASS\b", w) or reasoned_na(w) or TIER_SKIP.search(w) for w in walk):
            missing.append("Test matrix: the Real-environment walk has no PASS, doesn't-apply reason or skip line")
        elif (DEEP_TIER.search(matrix) or hotfix) and trigger:
            missing += check_walk_required(walk, trigger)
            if paid:
                missing += check_price_match(body, head, carry)
        if hotfix or (not TIER_SKIP.search(matrix) and not light):
            missing += check_fails_without(matrix)
    if not light and not hotfix:
        review = found.get("Review")
        title_review = next((t for _, t, _ in order if matches(t, "Review")), "")
        dual = bool(DEEP_TIER.search(matrix or "") or any(deep_path(f) for f in changed or ()
                    if not NOT_SERVED.search(f) and not NATIVE_TEST.search(f)))
        dual = dual or any(monitoring_path(f) for f in changed or ())
        missing += check_review(title_review + "\n" + (review or "") if review is not None else None,
                                head, review_carry if not DEEP_TIER.search(matrix or "") else None, dual)
    if hotfix:
        missing += check_hotfix(found, list(changed or ()))

    if matrix is not None and head:
        missing += check_matrix_head(order, head, carry)

    missing += check_regression(found.get("Regression check"), list(modified or ()), light, head, carry)
    missing += check_no_regression(found.get("Regression check"))

    prod = found.get("Prod data")
    if prod is None:
        if not light and not hotfix:
            missing.append(no_heading("Prod data"))
    elif not TIER_SKIP.search(prod):
        said = NO_FAILURE.sub("", re.sub(r"\b0 FAIL", "", prose_mask(prod, False)))
        if re.search(r"\bFAIL\b", said) and not re.search(r"\bPASS\b", said) and not DOES_NOT_APPLY.search(said):
            missing.append(Seen("Prod data: its only verdict is FAIL"))
        if not re.search(r"\b(PASS|FAIL)\b", prod) and not DOES_NOT_APPLY.search(prod):
            missing.append("Prod data: no verdict (PASS, FAIL or does not apply)")
        if not has_table(prod) and not reasoned_na(prod):
            missing.append("Prod data: no cohort table and no doesn't-apply reason")

    value_path = any(PAYMENT_PATH.search(f) or AUTH_PATH.search(f) for f in changed or ()
                     if not NOT_SERVED.search(f) and not NATIVE_TEST.search(f))
    missing += check_value_safety(found.get("Value safety"), matrix is not None and (
        DEEP_TIER.search(matrix) is not None or (hotfix and value_path)), head, carry)

    safety = found.get("Deploy safety")
    if safety is None:
        if not light and not hotfix:
            missing.append(no_heading("Deploy safety"))
    else:
        # Light and Hotfix skip the merge train: their Deploy safety section holds the installed-build lines.
        na = light or hotfix or reasoned_na(safety) or TIER_SKIP.search(safety) is not None
        if not re.search(r"merge[- ]train", safety, re.I) and not na:
            missing.append("Deploy safety: no merge-train result and no doesn't-apply reason")
        if not re.search(r"roll ?back", safety, re.I) and not na:
            missing.append("Deploy safety: no rollback and no doesn't-apply reason")
    if installed:
        missing += check_installed_builds(safety, light or (hotfix and trigger != "native"), contract_files(changed))
    missing += check_platform_limit(body, list(changed or ()))

    shots = found.get("Screenshots")
    comparison_pointer = bool(shots and re.search(r"^\s*Comparison video: see Verification runs\b", shots, re.M))
    if shots is None:
        missing.append(no_heading("Screenshots"))
    elif not comparison_pointer and not re.search(r"<img\s|<video\s|!\[[^\]]*\]\(|user-attachments/assets/",
                                                  prose_mask(shots), re.I):
        if not NO_SURFACE.search(shots) and not reasoned_na(shots):
            missing.append("Screenshots: no image and no stated no-visible-surface reason")
        elif not CHECKED_OUTPUTS.search(shots):
            missing.append(NO_OUTPUTS.format("Screenshots"))
        if route_reason(shots):
            missing.append(ROUTE_MSG.format("Screenshots"))
    elif light and pair_images(shots) < LIGHT_PAIR:
        missing.append(f"Screenshots: a Light PR posts its BEFORE/AFTER pair ({LIGHT_PAIR} images, or one composed "
                       f"pair whose alt names before and after); this section posts {pair_images(shots)}")

    missing += check_one_evidence_set(body, order)
    runs = found.get("Verification runs")
    missing += failed_scenarios(runs, shots)
    if runs is not None and shots is not None:
        missing += check_runs_above_screenshots(order)
    visible = comparison_pointer or bool(shots and (re.search(r"<img\s|!\[[^\]]*\]\(", prose_mask(shots), re.I)
                              or VIDEO.search(shots))) or bool(runs and VIDEO.search(runs))
    if visible:
        if runs and not VIDEO.search(runs) and route_reason(runs):
            missing.append(ROUTE_MSG.format("Verification runs"))
        missing += check_comparison_video(body, runs, head, order, carry)
        if len(re.findall(r"<video\b", body_html or "", re.I)) != 1:
            missing.append("Verification runs: rendered body must contain exactly one video player")
    elif runs is None:
        pass
    elif not VIDEO.search(runs) and (NO_SURFACE.search(runs) or reasoned_na(runs)):
        if not CHECKED_OUTPUTS.search(runs):
            missing.append(NO_OUTPUTS.format("Verification runs"))
        if route_reason(runs):
            missing.append(ROUTE_MSG.format("Verification runs"))
    else:
        if not has_table(runs):
            missing.append("Verification runs: no scenario table")
        if not VIDEO.search(runs):
            missing.append("Verification runs: no posted video")
        absent = [label for label in RUN_LABELS if label.lower() not in runs.replace("*", "").lower()]
        if absent:
            missing.append("Verification runs: no " + ", ".join(absent) + " line")

    if not light and not hotfix:
        missing += check_part_verdicts(found.get("Part verdicts"))
        missing += check_reuse(body)

    design = found.get("Design match")
    claimed = DESIGN_CLAIM.search(prose_mask(body)) is not None
    missing += check_design_match(design, tuple(design_boards or ()), claimed)
    if design is not None and head and table_blocks(design):
        missing += check_section_head(order, "Design match", head, carry)

    missing += check_parity(found.get("Parity"), PORT_CLAIM.search(f"{title}\n{brief}") is not None)

    missing += check_own_verdicts(found, body, missing, head, carry)

    collapsed = len(COLLAPSED.findall(body_html or ""))
    if collapsed:
        missing.append(f"Visible sections: {collapsed} collapsed <details> in body_html (add open)")
    if patches is not None:
        missing += check_money(body, patches)
        missing += check_surface_claim(body, patches)
    missing += check_after_deploy(body, changed)
    missing += check_images(body, body_html)
    missing += check_mobile(body)
    missing += check_small_phones(body)
    missing += check_phone_images(body)
    missing += check_image_widths(body)
    if unresolved:
        missing.append(f"Review threads: {unresolved} unresolved")
    return missing


def prose_mask(body, strip_inline=True):
    """body with every fenced code block, inline code span, HTML comment and bot badge image blanked to spaces, the same
    length, so offsets of a match in it point into body."""
    out, fence = [], None
    for line in body.splitlines(keepends=True):
        m = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if m:
            mark = m.group(1)
            if fence is None:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence):
                fence = None
            out.append(re.sub(r"[^\n]", " ", line))
            continue
        out.append(re.sub(r"[^\n]", " ", line) if fence else line)
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))
    text = re.sub(r"<!--.*?-->", blank, "".join(out), flags=re.S)
    text = BOT_BADGE.sub(blank, text)
    return re.sub(r"(`+)(?!`).+?(?<!`)\1(?!`)", blank, text) if strip_inline else text


def posted_images(body):
    """How many images the body posts: Markdown images with alt text plus <img> tags, outside code."""
    mask = prose_mask(body)
    return sum(1 for m in MD_IMAGE.finditer(mask) if m.group(1).strip()) + len(IMG_TAG.findall(mask))


def pair_images(body):
    """posted_images, with one composed pair (pr-evidence.py shots: one PNG, its alt naming before and after)
    counted as the two images it shows."""
    mask = prose_mask(body)
    alts = [m.group(1) for m in MD_IMAGE.finditer(mask) if m.group(1).strip()]
    for m in IMG_ATTRS.finditer(mask):
        alt = re.search(r'\balt="([^"]*)"', m.group(1), re.I)
        alts.append(alt.group(1) if alt else "")
    return sum(2 if re.search(r"\bbefore\b.*\bafter\b", a, re.I) else 1 for a in alts)


def check_images(body, body_html):
    """A FAIL row when body_html renders fewer <img> than the body posts: one did not render."""
    posted, rendered = posted_images(body), len(IMG_TAG.findall(body_html or ""))
    if rendered >= posted:
        return []
    as_text = len(re.findall(r"&lt;img\b", body_html or "", re.I))
    return [f"Images: the body posts {posted} images but body_html renders {rendered}"
            + (f"; {as_text} <img> tags show as text" if as_text else "")
            + ". A raw double quote in an alt ends the attribute: escape it (python3 ~/.agents/bin/pr-evidence.py "
            "size-images BODY.md) and save the body again"]


PHONE = re.compile(r"\b(?:phone|mobile|iphone|android|390\s*[x\u00d7]|ios)\b", re.I)
NO_MOBILE = re.compile(r"^\s*(?:[-*]\s*)?\**No mobile surface\**\s*:\s*\S", re.I | re.M)


PHONE_W = 300           # a phone frame shown at a phone's own display width
PHONE_PAIR_W = 600      # a before/after pair of phone frames side by side
PHONE_MAX = 400
PAIR = re.compile(r"\bbefore\b.*\bafter\b|\bpair\b", re.I)
EVIDENCE_MARK = "<!-- pr-evidence -->"
IMG_ATTRS = re.compile(r"<img\b([^>]*)>", re.I)


def check_phone_images(body):
    """FAIL rows for a phone image shown too wide (2026-12-03: "the mobile ones are too wide"): a Markdown phone
    image renders at the full body width, and an <img> phone image wider than PHONE_MAX (a before/after pair:
    2 x PHONE_MAX) does too. And a body with images but no EVIDENCE_MARK was not sized by pr-evidence.py."""
    mask = prose_mask(body)
    rows = []
    for m in MD_IMAGE.finditer(mask):
        alt = m.group(1)
        if alt.strip() and PHONE.search(alt) and not re.search(r"\bdesktop\b", alt, re.I):
            rows.append(f"Phone images: \"{alt[:50]}\" is a Markdown image, shown full width; size it "
                        f"(python3 ~/.agents/bin/pr-evidence.py size-images BODY.md: {PHONE_W} px, a pair {PHONE_PAIR_W})")
    for m in IMG_ATTRS.finditer(mask):
        alt = (re.search(r'\balt="([^"]*)"', m.group(1)) or [None, ""])[1]
        width = re.search(r'\bwidth="?(\d+)', m.group(1))
        if not PHONE.search(alt) or re.search(r"\bdesktop\b", alt, re.I):
            continue
        limit = 2 * PHONE_MAX if PAIR.search(alt) else PHONE_MAX
        if not width or int(width.group(1)) > limit:
            rows.append(f"Phone images: \"{alt[:50]}\" shows at {width.group(1) + ' px' if width else 'full width'}, "
                        f"over {limit} px")
    if posted_images(body) and EVIDENCE_MARK not in body:
        rows.append("Evidence: images posted without bin/pr-evidence.py (no pr-evidence marker); compose and size them "
                    "through /sk:ship-screenshot-changes, which runs pr-evidence.py shots and size-images")
    return rows


WIDTH_MAX = 800         # the widest any PR body image shows (a desktop frame); a phone frame is PHONE_W


def check_image_widths(body):
    """FAIL rows for a body image with no width cap: GitHub draws a Markdown image or an <img> without width at the
    full column, filling a phone screen (Simon, 15 Dec 2026: "the images shouldn't be full width on mobile").
    Phone-named images are check_phone_images' rows; this covers every other image."""
    mask = prose_mask(body)
    rows = []
    for m in MD_IMAGE.finditer(mask):
        alt = m.group(1)
        if alt.strip() and not (PHONE.search(alt) and not re.search(r"\bdesktop\b", alt, re.I)):
            rows.append(f"Image widths: \"{alt[:50]}\" is a Markdown image, shown full width; size it "
                        f"(python3 ~/.agents/bin/pr-evidence.py size-images BODY.md)")
    for m in IMG_ATTRS.finditer(mask):
        alt = (re.search(r'\balt="([^"]*)"', m.group(1)) or [None, ""])[1]
        if PHONE.search(alt) and not re.search(r"\bdesktop\b", alt, re.I):
            continue
        width = re.search(r'\bwidth="?(\d+)', m.group(1))
        if not width or int(width.group(1)) > WIDTH_MAX:
            rows.append(f"Image widths: \"{alt[:50]}\" shows at {width.group(1) + ' px' if width else 'full width'}; "
                        f"cap every image ({PHONE_W} a phone frame, {WIDTH_MAX} at most)")
    return rows


def check_mobile(body):
    """A FAIL row when the body posts screenshots or recordings and none is at phone width, unless it states
    `No mobile surface: <why>` (Simon, 2026-12-03, on a desktop-only PR: "fix the config so that it doesn't miss
    mobile screenshots and recordings"). A phone image names its viewport in its alt (phone, mobile, iPhone,
    Android, 390x); a phone recording names it in its heading or the line before it."""
    mask = prose_mask(body)
    if NO_MOBILE.search(mask):
        return []
    alts = [m.group(1) for m in MD_IMAGE.finditer(mask) if m.group(1).strip()]
    alts += re.findall(r"<img\b[^>]*\balt=\"([^\"]*)\"", mask, re.I)
    rows = []
    if alts and not any(PHONE.search(a) for a in alts):
        rows.append("Mobile: no screenshot is at phone width (name the viewport in its alt, e.g. \"..., phone\")")
    lines = mask.splitlines()
    videos = [i for i, line in enumerate(lines) if VIDEO.search(line) and "<img" not in line.lower()]
    near = lambda i: " ".join(lines[max(0, i - 3):i + 1])
    if videos and not any(PHONE.search(near(i)) for i in videos):
        rows.append("Mobile: no recording is at phone width (name it in its heading, e.g. \"### Checkout, phone\")")
    if rows:
        rows[-1] += "; or state `No mobile surface: <why>` when the change has none"
    return rows


PHONE_SIZES = ("320x568", "360x640", "375x667", "390x844", "402x874", "430x932")   # bin/visual-check.py --phones
PHONES_LINE = re.compile(r"^\s*(?:[-*]\s*)?\**Phones checked\**\s*:\**(.*)$", re.I | re.M)
PHONES_HELP = "run python3 ~/.agents/bin/visual-check.py <page> --phones --against <the page on main> and post its last line"


def check_small_phones(body):
    """A FAIL row when the body posts media and no line proves that every control of the changed screens takes a tap on small
    phones, in both engines. 25 Dec 2026: a headline lay over a close button at 320 wide, and pictures, "it is in the page" and a
    green Chromium run all missed it. A native screen names its two simulators, the smallest supported one first."""
    mask = prose_mask(body)
    if NO_MOBILE.search(mask) or not (posted_images(body) or VIDEO.search(mask)):
        return []
    lines = [m.group(1) for m in PHONES_LINE.finditer(mask)]
    if not lines:
        return ["Small phones: no 'Phones checked:' line; " + PHONES_HELP]
    rows = []
    for line in lines:
        native = re.match(r"\s*native\b", line, re.I)
        sizes = set(re.findall(r"\b\d{3}x\d{3,4}\b", line))
        taps, failing = re.search(r"\b(\d+) taps\b", line), re.search(r"\b(\d+)(?: of \d+ rows)? failing\b", line)
        why = ("two simulator sizes are owed" if native and len(sizes) < 2 else
               "sizes missing: " + ", ".join(s for s in PHONE_SIZES if s not in sizes) if not native and set(PHONE_SIZES) - sizes else
               "WebKit and Chromium are both owed" if not native and not re.search(r"\bWebKit\b.*\bChromium\b|\bChromium\b.*\bWebKit\b", line) else
               "no control was tapped" if not taps or not int(taps[1]) else
               "it does not say how many rows fail" if not failing else
               f"{failing[1]} failing" if int(failing[1]) else
               "a control moved and nobody named why" if "NOT NAMED" in line else
               "the page was not compared with main; say 'moved: new screen' for one main does not have" if re.search(r"\bnot compared\b", line) or not re.search(r"\bmoved:", line) else "")
        if why:
            rows.append(f"Small phones: {why}; {PHONES_HELP}")
    return rows


# Evidence carries across catch-up commits once Simon ordered the PR merged (2026-12-08: "after I tell you to merge
# something ... you should [not] update the videos or screenshots in the PR. Like, that's just a waste of time").
CATCH_UP_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__|e2e|spec|fixtures|docs?|dev-docs|adr)/|[._-](?:test|spec)\.[a-z0-9]+$"
                           r"|\.md$|^\.github/|^\.circleci/|(?:^|/)(?:lefthook\.ya?ml|codecov\.ya?ml|\.fallow[^/]*"
                           r"|\.gitleaksignore)$", re.I)
MIGRATION_STAMP = re.compile(r"(?<![0-9])\d{14}(?=_)")


def catch_up_commit(commit, files):
    """"" when one commit after the evidence head is catch-up only: a 2-parent merge (main merged in, conflicts resolved
    inside it), a migration renumber (MANIFEST.txt and renames whose names differ only in the 14-digit stamp, with no
    content change), or test, CI and docs files only; else the first file that can change what a person sees."""
    if len(commit.get("parents") or []) >= 2:
        return ""
    if not files:
        return "files that could not be read"
    for f in files:
        name, old = str(f.get("filename") or ""), str(f.get("previous_filename") or "")
        if name.rsplit("/", 1)[-1] == "MANIFEST.txt" or CATCH_UP_PATH.search(name):
            continue
        if (f.get("status") == "renamed" and old and not f.get("changes")
                and MIGRATION_STAMP.sub("#", old) == MIGRATION_STAMP.sub("#", name) != name):
            continue
        return name
    return ""


def evidence_carries(commits, named, files_of):
    """(True, "") when evidence written for head `named` still holds at the PR's head: `named` is one of the PR's
    commits and every later one is catch-up only (catch_up_commit); else (False, why). files_of(sha) lists a
    commit's files."""
    shas = [str(c.get("sha") or "").lower() for c in commits]
    at = next((i for i, sha in enumerate(shas) if sha.startswith(named.lower())), None)
    if at is None:
        return False, f"head {named} is not on the PR"
    for c in commits[at + 1:]:
        why = catch_up_commit(c, [] if len(c.get("parents") or []) >= 2 else files_of(c["sha"]))
        if why:
            return False, f"commit {str(c['sha'])[:9]} changes {why}"
    return True, ""


def rerun_plan(commits, passed, files_of):
    """("CARRY", why) when every commit after `passed` (the head whose harness stages last passed) is catch-up
    only: the PR owes its local gates, affected tests and CI, and no harness stage re-runs. ("RERUN", why) names
    the first commit that changed product files: re-run only the stages that read those files."""
    ok, why = evidence_carries(commits, passed, files_of)
    if ok:
        return "CARRY", "catch-up commits only: run local gates, affected tests and CI; re-run no harness stage"
    return "RERUN", why


def class_evidence_order(repo, pr, head, root=None):
    """An evidence waiver binds to the current repository, PR and immutable head."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import decision_ledger
        root = decision_ledger.root_of(root or os.getcwd())
        facts = gh("pr", "view", str(pr), "--repo", repo, "--json", "number,url,headRefOid,files,changedFiles,author,headRefName,isCrossRepository")
        order = decision_ledger.class_order_for(root, str(pr), facts, repo=repo, head=head)
        if order and order.get('action') == 'merge':
            journal = decision_ledger
            state = decision_ledger.policy_states(root, repo)
            control = journal.policy_native_control({}, root, repo, str(pr), state, pr=facts)
            if control and not control[1] and control[0] >= journal._instant(order.get('ts')):
                return None
        return order if order and order.get("action") == "merge" and order.get("verified") else None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return None


# The marks of a pull request a bot built from a member's suggestion: its branch, or a trailer in any commit. Labels, title and
# body are not read, because anyone can edit those. A person reads and merges it, so no standing class of change covers it.
WISH_BRANCH = "sre-wish/"
WISH_MARK = "wish"
COMMITS_LISTED = 250  # GitHub lists no more commits of one pull request
COMMITS_JQ = ('.[] | .sha + (if (.commit.message | ascii_downcase | test("(^|\\n)[ \\t]*sre-wish[ \\t]*:")) then " %s" else "" end)'
              % WISH_MARK)


def his_word_failures(repo, pr, head, branch, marked, listed):
    """Refuse a pull request built from a member's suggestion until his own logged merge word names it."""
    if not (branch.startswith(WISH_BRANCH) or marked or listed >= COMMITS_LISTED):
        return []
    if merge_ordered(repo, pr, head=head, classes=False, conditional=True):  # his word names it; the other rows prove its condition
        return []
    why = ("it builds a member's suggestion" if branch.startswith(WISH_BRANCH) or marked else
           "it has more commits than GitHub lists, so one may build a member's suggestion")
    return [f"His word: {why}; it merges only on Simon's own logged merge word for #{pr}"]


def finish_line_failures(repo,pr,head,root=None):
    import finish_line_ledger
    import decision_ledger
    status=finish_line_ledger.merge_status(decision_ledger.root_of(root or os.getcwd()),repo,str(pr),head)
    return [] if status['state']=='clear' else ['Finish line: '+status['reason']]


def merge_ordered(repo, pr, root=None, head=None, classes=True, conditional=False):
    """The order's id (or the class order's row) when the project's decision ledger (bin/decision_ledger.py: signed lines logged only from Simon's typed
    prompt) holds a pending, queued or executed merge decision bound to the PR, or a verified relay token for it; else False. One that waits for his own condition is none yet: this
    gate is what proves it, so it waives nothing here (`conditional`: count it all the same)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import decision_ledger
        root=decision_ledger.root_of(root or os.getcwd())
        standard=class_evidence_order(repo, pr, head, root) if classes and head else None
        if standard:return standard
        orders = decision_ledger.merge_orders(root, repo, pr, head)
        return next((d["id"] for d in (orders if conditional else decision_ledger.given(orders))), False)
    except Exception:
        return False


# references/testing-strategy.md § A merge order waives evidence-only rows: these rows hold evidence for a human
# reviewer (the comparison video, its chapters, written scenario verdicts, screenshots and their refresh). Simon's
# logged merge order covers them always; a posted scenario that FAILED (FOUND) is covered only when he walked the
# change himself (a SIMON_WALK line) or the PR states no visible surface. Every other row (tests, CI, review threads, prod data, deploy and value safety) is never waived.
EVIDENCE_ROWS = ("Verification runs", "Screenshots")
# A missing text line his order also covers; the gate prints it and opens a row to add it after the merge.
TEXT_LINE_ROWS = ("Money", "After-deploy check")
# Money, access and data: no agent leaves one of these open, by row name and by the part a mixed row names (bin/merge_record.py waive).
VALUE_ROWS = ("Money", "Price match", "Value safety", "Prod data", "Deploy safety", "Security")
NO_AGENT_ROWS = VALUE_ROWS + ("His word",)
# An open blocking result is a reader's "fix this": only that reader closes it, after reading again.
VALUE_PARTS = ("Paid paths", "payment or entitlement path", "ship-verify-with-prod-data", "security-review")
NO_AGENT_PARTS = VALUE_PARTS + ("open blocking result",)


def value_rows(texts):
    """The rows of money, access or data: the only ones his own merge order does not carry past a merge (bin/merge_record.py)."""
    return [t for t in texts if t.split(":", 1)[0] in VALUE_ROWS or any(part in t for part in VALUE_PARTS)]

def no_agent_rows(texts):
    return [t for t in texts if t.split(":", 1)[0] in NO_AGENT_ROWS or any(part in t for part in NO_AGENT_PARTS)]


FOUND, REGRESSED = "a posted scenario FAILED", "a posted regression check FAILED"
SIMON_WALK = re.compile(r"^[ \t>*_-]*(?:walked by simon|simon(?:'|\u2019)s walk)\W{0,3}:\**\s*\S+(?:\s+\S+){2,}",
                        re.I | re.M)


def evidence_waiver(missing, body, ordered):
    """(kept, waived): the missing rows split into those Simon's merge order waives and the rest. Nothing is waived
    unless `ordered` (merge_ordered). A posted scenario that FAILED stays, unless the body records his own walk
    (SIMON_WALK) or states no visible surface in Screenshots with no image posted there. A failed regression check
    (REGRESSED) always stays. The count of review rounds (ROUNDS_OVER) is waived too, unless any other Review row is open."""
    if not ordered:
        return list(missing), []
    shots = sections(body)[0].get("Screenshots") or ""
    no_surface = bool(shots) and (NO_SURFACE.search(shots) or reasoned_na(shots)) and not re.search(
        r"<img\s|<video\s|!\[[^\]]*\]\(|user-attachments/assets/", prose_mask(shots), re.I)
    standard=isinstance(ordered,dict) and ordered.get('standard_change') is True
    seen = standard or SIMON_WALK.search(prose_mask(body)) or no_surface
    waived = [m for m in missing if m.split(":", 1)[0] in EVIDENCE_ROWS and REGRESSED not in m and (seen or FOUND not in m)]
    waived += [m for m in missing if m == ROUNDS_OVER and not any(o.startswith("Review:") and o != m for o in missing)]
    waived += [m for m in missing if m.split(":", 1)[0] in TEXT_LINE_ROWS]
    return [m for m in missing if m not in waived], waived


def review_carry_for(head, root=None):
    """Ask the receipt owner's native git rule; review carry needs no merge order."""
    cache = {}
    def carry(named):
        if named not in cache:
            try:
                result = subprocess.run(['bash', str(HERE.parent/'hooks/intent-ledger.sh'),
                                         'receipt-carries', named, head], cwd=root or os.getcwd(),
                                        capture_output=True, text=True, timeout=15)
                cache[named] = result.returncode == 0 and result.stdout.strip() == 'CARRY'
            except (OSError, subprocess.SubprocessError):
                cache[named] = False
        return cache[named]
    return carry


def carry_for(repo, pr, head):
    """carry(named) for check_body, or None when Simon has not ordered the PR merged."""
    if not head or not merge_ordered(repo, pr, head=head, classes=False):
        return None
    cache = {}

    def files_of(sha):
        if sha not in cache:
            cache[sha] = gh("api", f"repos/{repo}/commits/{sha}").get("files") or []
        return cache[sha]

    def carry(named):
        try:
            commits = cache.setdefault("_commits", gh("api", f"repos/{repo}/pulls/{pr}/commits?per_page=100"))
            ok, why = evidence_carries(commits, named, files_of)
        except (RuntimeError, ValueError, KeyError, TypeError) as err:
            ok, why = False, str(err)[:160]
        print(f"pr-landing-gate: note {repo}#{pr}: evidence for head {named} "
              + ("carries to the head (merge ordered, catch-up commits only)" if ok else f"does not carry: {why}"),
              file=sys.stderr)
        return ok
    return carry


def gh_out(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"gh {args[0]} {args[1] if len(args) > 1 else ''} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def gh(*args):
    return json.loads(gh_out(*args))


def gh_lines(*args):
    return [ln.strip() for ln in gh_out(*args).splitlines() if ln.strip()]


def parse_patches(changed, lines):
    """{file: patch or None} for every changed file; a rename with no edit has an empty patch."""
    patches = {f: None for f in changed}
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("filename"):
            patch = row.get("patch")
            patches[row["filename"]] = "" if patch is None and row.get("status") == "renamed" else patch
    return patches


COMPARE_FILES = 300  # GitHub lists at most this many files for a comparison, so a full list may be cut


def own_files(repo, data, changed):
    """The changed files a stacked PR brings itself. On a base that lags behind the default branch, GitHub also lists every file the
    default branch brought in through a merge; those equal the default branch and are left out. A file the base branch changed itself
    stays: the PR may take that change back, which also equals the default branch. Unread or cut off: nothing is left out."""
    base = data.get("base") or {}
    default, head = (base.get("repo") or {}).get("default_branch") or "", (data.get("head") or {}).get("sha") or ""
    if not default or not head or base.get("ref") in (None, "", default):
        return set(changed)
    try:
        ahead, below = (gh_lines("api", f"repos/{repo}/compare/{quote(default, safe='')}...{quote(end, safe='')}",
                                 "--jq", ".files[] | .filename, (.previous_filename // empty)") for end in (head, base["ref"]))
    except RuntimeError as exc:
        print(f"pr-landing-gate: note {repo}: own files of the stacked PR not read ({exc}); every listed file counts", file=sys.stderr)
        return set(changed)
    return set(changed) if max(len(ahead), len(below)) >= COMPARE_FILES else set(changed) & (set(ahead) | set(below))


def fetch(repo, pr):
    owner, name = repo.split("/", 1)
    data = gh("api", f"repos/{repo}/pulls/{pr}", "-H", "Accept: application/vnd.github.full+json")
    unresolved, after = 0, None
    while True:
        args = ["api", "graphql", "-f", "query=" + THREADS_QUERY, "-F", f"owner={owner}",
                "-F", f"name={name}", "-F", f"pr={pr}"]
        if after:
            args += ["-F", f"after={after}"]
        threads = gh(*args)["data"]["repository"]["pullRequest"]["reviewThreads"]
        unresolved += sum(1 for t in threads["nodes"] if not t["isResolved"])
        if not threads["pageInfo"]["hasNextPage"]:
            break
        after = threads["pageInfo"]["endCursor"]
    statuses = "|".join(PRE_EXISTING)
    files = gh_lines("api", f"repos/{repo}/pulls/{pr}/files", "--paginate",
                     "--jq", f'.[] | select(.status | test("^({statuses})$")) | .filename')
    changed = gh_lines("api", f"repos/{repo}/pulls/{pr}/files", "--paginate", "--jq", ".[] | .filename, (.previous_filename // empty)")
    own = own_files(repo, data, changed)
    files, changed = [f for f in files if f in own], [f for f in changed if f in own]
    roots = gh_lines("api", f"repos/{repo}/contents", "--jq", '.[] | select(.type == "dir") | .name')
    patches = parse_patches(changed, gh_lines("api", f"repos/{repo}/pulls/{pr}/files", "--paginate",
                                              "--jq", ".[] | {filename, status, patch} | tojson"))
    patches = {f: text for f, text in patches.items() if f in own}
    ignore, warning = installed_ignore(repo) if ships_native_app(roots) else ((), "")
    if warning:
        print(f"pr-landing-gate: note {repo}#{pr}: {warning}", file=sys.stderr)
    installed = reaches_installed_builds(changed, roots, ignore)
    head = (data.get("head") or {}).get("sha") or ""
    return (data.get("body") or "", data.get("body_html") or "", unresolved, files, installed, head,
            ships_native_app(roots), changed, data.get("title") or "", data.get("created_at"), patches)


COMMENTS_QUERY = """query($owner:String!,$name:String!,$pr:Int!,$after:String){
  repository(owner:$owner,name:$name){pullRequest(number:$pr){author{login}
    comments(first:100,after:$after){nodes{id databaseId isMinimized body author{login}}
      pageInfo{hasNextPage endCursor}}}}}"""


def fetch_comments(repo, pr):
    """(PR author login, [{id, databaseId, author, body, isMinimized}]) for every issue comment on the PR."""
    owner, name = repo.split("/", 1)
    out, after = [], None
    while True:
        args = ["api", "graphql", "-f", "query=" + COMMENTS_QUERY, "-F", f"owner={owner}",
                "-F", f"name={name}", "-F", f"pr={pr}"]
        if after:
            args += ["-F", f"after={after}"]
        pull = gh(*args)["data"]["repository"]["pullRequest"]
        author = (pull.get("author") or {}).get("login") or ""
        out += [{**c, "author": (c.get("author") or {}).get("login") or ""} for c in pull["comments"]["nodes"]]
        if not pull["comments"]["pageInfo"]["hasNextPage"]:
            return author, out
        after = pull["comments"]["pageInfo"]["endCursor"]


def viewer():
    """The authenticated gh login: the account our agents post PR comments as; "" when it cannot be read."""
    try:
        return gh_out("api", "user", "--jq", ".login").strip()
    except RuntimeError:
        return ""


def feedback_count(repo, pr):
    """Every review and review comment on the PR, plus every comment a person (not a bot) posted on it.

    A bot comment (a ticket link, a CI runner note) is no review feedback; a bot review is."""
    reviews = gh_lines("api", f"repos/{repo}/pulls/{pr}/reviews", "--paginate", "--jq", ".[] | .id")
    inline = gh_lines("api", f"repos/{repo}/pulls/{pr}/comments", "--paginate", "--jq", ".[] | .id")
    people = gh_lines("api", f"repos/{repo}/issues/{pr}/comments", "--paginate", "--jq",
                      '.[] | select(.user.type != "Bot") | .id')
    return len(reviews) + len(inline) + len(people)


READER = re.compile(r"(Claude|OpenAI|Codex) reader: ([A-Za-z0-9_.-]+) head ([0-9a-f]{7,40}): "
                    r"(SHIP|FIX|FAIL|BLOCKED|SKIPPED|TIMEOUT|EMPTY)(?:; output: ([^|\n]*))?", re.I)


def reader_verdicts(body):
    """Each reader's last line in the PR text: who, the verdict, on which commit, and where the report lies."""
    last = {}
    for who, ident, commit, verdict, where in READER.findall(re.sub(r"[*`]", "", prose_mask(body or "", strip_inline=False))):
        last[who.casefold(), ident] = {"who": f"{who} {ident}", "verdict": verdict.upper(), "head": commit.lower(), "where": where.strip()}
    return list(last.values())


def record_result(repo, pr, head, missing, branch="", body="", waived=(), ordered=None):
    """One row per run in the record bin/merge_record.py owns: bin/pr_status.py shows the newest result at a head and a merge
    reads it. Whoever runs the gate leaves it, so a Sub-orchestrator's pass counts like the Orchestrator's (24 Dec 2026: two
    passed PRs read "no proof at this head")."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import merge_record
        order = ordered.get("id") if isinstance(ordered, dict) else ordered
        merge_record.add({"repo": repo, "pr": pr, "branch": branch, "head": head, "source": "gate", "result": "FAIL" if missing else "PASS",
                          "missing": len(missing), "rows": merge_record.short(missing),
                          # judged on the whole text, before the cut
                          "seen": merge_record.short(m for m in missing if isinstance(m, Seen)),
                          "red": merge_record.short(m for m in missing if isinstance(m, Seen) and not isinstance(m, Unproven)), "no_agent": merge_record.short(no_agent_rows(missing)),
                          "readers": reader_verdicts(body),
                          **({"waiver": {"by": "owner", "order": order if isinstance(order, str) else "", "rows": merge_record.short(waived)}} if waived else {})})
    except Exception as exc:  # the verdict stands without its row
        print(f"pr-landing-gate: result not recorded ({type(exc).__name__})", file=sys.stderr)


def rendered(repo, text):
    """The text as GitHub shows it, without posting it anywhere."""
    done = subprocess.run(["gh", "api", "markdown", "--input", "-"], input=json.dumps(dict(text=text, mode="gfm", context=repo)),
                          capture_output=True, text=True, timeout=30)
    if done.returncode:
        raise RuntimeError(done.stderr.strip() or "GitHub did not render the text")
    return done.stdout


def file_at(repo, sha, name):
    """A whole text file of the PR's head; None when it is not there (a removed file) or is no text."""
    done = subprocess.run(["gh", "api", f"repos/{repo}/contents/{quote(name)}?ref={sha}", "-H", "Accept: application/vnd.github.raw"], capture_output=True, timeout=60)
    if done.returncode:
        if b"404" in done.stderr:
            return None
        raise RuntimeError("GitHub did not give the file")
    return None if b"\0" in done.stdout else done.stdout.decode("utf-8", "replace")


NO_TEXT = re.compile(r"\.(?:png|jpe?g|gif|webp|avif|ico|icns|pdf|mp4|mov|webm|mp3|wav|m4a|woff2?|ttf|otf|zip|gz|jar|aab|apk|ipa|so|dylib|a|wasm|keystore|car|bin)$", re.I)


def added_text(patch):
    """The added lines at their own line numbers, so what gitleaks names is the line of the real file."""
    out, at = {}, 0
    for line in patch.splitlines():
        head = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line)
        if head:
            at = int(head[1])
        elif line.startswith("+"):
            at = max(at, 1)
            out[at] = line[1:]
            at += 1
        elif not line.startswith(("-", "\\")):
            at += 1
    return "\n".join(out.get(n, "") for n in range(1, max(out, default=0) + 1))


def secret_failures(patches, fetch=lambda name: None):
    """A key in the PR's added lines, found by gitleaks: the rule and the file, never the value. A file that could not be searched is a row
    too. FETCH(name) gives a whole file of the PR's head, None when it is not there: GitHub leaves out the patch of a large file."""
    rows, texts = [], {}
    for name, patch in sorted((patches or {}).items()):
        try:
            text = added_text(patch) if patch is not None else "" if NO_TEXT.search(name) else fetch(name) or ""
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as why:
            rows.append(f"Secrets: {name} was not searched for keys: it could not be read ({type(why).__name__}); run the gate again")
            continue
        if text.strip():
            texts[name] = text
    if not texts:
        return rows
    with tempfile.TemporaryDirectory() as folder:
        for name, text in texts.items():
            path = Path(folder, "files", os.path.normpath("/" + name).lstrip("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        ignore = Path(folder, "ignore")
        try:
            ignore.write_text(fetch(".gitleaksignore") or "", encoding="utf-8")
            rules = Path(folder, "rules.toml")  # ours: a PR may change its own rule file, and that would switch the search off
            rules.write_text("[extend]\nuseDefault = true\n", encoding="utf-8")
            done = subprocess.run(["gitleaks", "dir", ".", "--config", str(rules), "--no-banner", "--redact=100", "--exit-code", "9", "--ignore-gitleaks-allow", "--gitleaks-ignore-path", str(ignore),
                                   "--report-format", "json", "--report-path", "-"], cwd=Path(folder, "files"), capture_output=True, text=True, timeout=120,
                                  env={k: v for k, v in os.environ.items() if not k.startswith("GITLEAKS_")})
            if done.returncode not in (0, 9):
                raise RuntimeError(f"exit {done.returncode}")
            found = json.loads(done.stdout) if done.returncode == 9 else []
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as why:
            return rows + [f"Secrets: the added lines of {len(texts)} files were not searched for keys ({type(why).__name__}: gitleaks has to be installed and to finish); run the gate again"]
    for name in sorted({x["File"] for x in found}):
        marks = sorted({x["Fingerprint"] for x in found if x["File"] == name})
        rows.append(f"Secrets: {name} adds what looks like a key; take it out and change that key, or, when it is none, add to the repo's .gitleaksignore: {', '.join(marks[:4])}")
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--pr", required=True, type=int)
    ap.add_argument("--body", metavar="FILE", help="check this text before it is posted; records nothing")
    ap.add_argument("--design-board", action="append", default=[],
                    help="a board the session recorded (repeatable); its Design match row must PASS")
    ap.add_argument("--brief", action="append", default=[],
                    help="a file holding the ticket or brief text (repeatable); naming a port there owes ## Parity")
    ap.add_argument("--feedback-count", action="store_true",
                    help="print the PR's reviews, review comments and non-bot comments, then exit")
    ap.add_argument("--class-evidence-waiver", action="store_true",
                    help="check the evidence-only stage waiver for an exact current class-policy head")
    ap.add_argument("--generation-policy", action="store_true", help="read the native PR opening generation independently of local commits")
    ap.add_argument("--security-policy", action="store_true", help="read the existing-PR security-stage cutoff")
    ap.add_argument("--completion-policy", action="store_true", help="read the existing-PR completion-format cutoff")
    ap.add_argument("--head", help="full current PR commit for --class-evidence-waiver")
    ap.add_argument("--rerun-plan", metavar="SHA",
                    help="the head that last passed: print CARRY or RERUN for the commits after it, then exit")
    args = ap.parse_args()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
        print(f"pr-landing-gate: usage: --repo must be owner/name, got {args.repo}", file=sys.stderr)
        return 2
    if args.generation_policy:
        try:
            record=gh('api',f'repos/{args.repo}/pulls/{args.pr}')
            if record.get('state') != 'open' or record.get('number') != args.pr: return 1
            if not record.get('created_at'): return 1
            legacy=not result_required(record['created_at'])
            print(f'GENERATION_{"LEGACY" if legacy else "NEW"}:{args.repo}#{args.pr}')
            return 0
        except (RuntimeError,ValueError,KeyError,TypeError): return 1
    if args.security_policy:
        if not re.fullmatch(r"[0-9a-f]{40}", args.head or ''):
            return 2
        try:
            record = gh('api', f'repos/{args.repo}/pulls/{args.pr}')
            if record.get('head',{}).get('sha') != args.head:
                return 1
            if result_required(record.get('created_at'), 'SECURITY_RESULT_SCHEMA=1', 'hooks/intent-ledger.sh'):
                return 1
            print(f'LEGACY_SECURITY:{args.repo}#{args.pr}@{args.head}')
            return 0
        except (RuntimeError, ValueError, KeyError, TypeError):
            return 1
    if args.completion_policy:
        if not re.fullmatch(r"[0-9a-f]{40}", args.head or ''):
            return 2
        try:
            record = gh('api', f'repos/{args.repo}/pulls/{args.pr}')
            if record.get('head',{}).get('sha') != args.head:
                return 1
            if result_required(record.get('created_at'), 'STAGE_RESULT_SCHEMA=1', 'hooks/intent-ledger.sh'):
                return 1
            print(f'LEGACY_COMPLETION:{args.repo}#{args.pr}@{args.head}')
            return 0
        except (RuntimeError, ValueError, KeyError, TypeError):
            return 1
    if args.feedback_count:
        try:
            print(feedback_count(args.repo, args.pr))
        except RuntimeError as err:
            print(f"pr-landing-gate: FETCH FAILED {args.repo}#{args.pr}: {err}", file=sys.stderr)
            return 2
        return 0
    if args.rerun_plan:
        try:
            commits = gh("api", f"repos/{args.repo}/pulls/{args.pr}/commits?per_page=100")
            verdict, why = rerun_plan(commits, args.rerun_plan,
                                      lambda sha: gh("api", f"repos/{args.repo}/commits/{sha}").get("files") or [])
        except (RuntimeError, ValueError, KeyError, TypeError) as err:
            print(f"pr-landing-gate: FETCH FAILED {args.repo}#{args.pr}: {err}", file=sys.stderr)
            return 2
        print(f"{verdict} {args.repo}#{args.pr} since {args.rerun_plan[:9]}: {why}")
        return 0 if verdict == "CARRY" else 1
    if args.class_evidence_waiver:
        if not re.fullmatch(r"[0-9a-f]{40}", args.head or ""):
            return 2
        if not class_evidence_order(args.repo, args.pr, args.head):
            return 1
        print(f"CLASS_EVIDENCE_WAIVER:{args.repo}#{args.pr}@{args.head}")
        return 0
    try:
        (body, body_html, unresolved, modified, installed, head, native, changed, title, created_at,
         patches) = fetch(args.repo, args.pr)
        if args.body:
            body = Path(args.body).read_text(encoding="utf-8")
            body_html = rendered(args.repo, body)
        author, comments = fetch_comments(args.repo, args.pr)
        listed = [c.split() for c in gh_lines("api", f"repos/{args.repo}/pulls/{args.pr}/commits", "--paginate", "--jq", COMMITS_JQ)]
        pr_commits = [c[0] for c in listed if c]
        branch = "".join(gh_lines("api", f"repos/{args.repo}/pulls/{args.pr}", "--jq", ".head.ref"))
        ours = viewer() or author
        brief = "\n".join(Path(f).read_text(encoding="utf-8", errors="replace") for f in args.brief)
    except (RuntimeError, KeyError, TypeError, ValueError, OSError) as err:
        print(f"pr-landing-gate: FETCH FAILED {args.repo}#{args.pr}: {err}", file=sys.stderr)
        return 2
    if len(body.strip()) < 200 or not body_html.strip():
        print(f"pr-landing-gate: FETCH FAILED {args.repo}#{args.pr}: body empty or under 200 chars",
              file=sys.stderr)
        return 2
    missing = check_body(body, body_html, unresolved, modified, installed, head, native, changed,
                         args.design_board, carry_for(args.repo, args.pr, head), title, brief,
                         sensitive=result_required(created_at), review_carry=review_carry_for(head), patches=patches)
    if tidied := layout_only(patches):
        print(f"pr-landing-gate: note {args.repo}#{args.pr}: only the layout changed in {', '.join(tidied[:8])}: put back each file the work never touched", file=sys.stderr)
    if any(m.startswith("After-deploy check:") for m in missing):
        try:
            import obligations
            if obligations.product_gate_not_applicable(os.getcwd(), args.repo, head, body):
                missing = [m for m in missing if not m.startswith("After-deploy check:")]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # an unread repository keeps the row
    missing, format_notes = result_rollout(missing, created_at)
    for note in format_notes:
        print(f'pr-landing-gate: note {args.repo}#{args.pr}: existing PR, migrate result format: {note}')
    missing += finish_line_failures(args.repo,args.pr,head)
    missing += secret_failures(patches, lambda name: file_at(args.repo, head, name))
    missing += his_word_failures(args.repo, args.pr, head, branch, any(WISH_MARK in c[1:] for c in listed), len(listed))
    missing += check_evidence_comments(comments, ours, body)
    missing += check_before_base(body, pr_commits)
    ordered = bool(missing) and merge_ordered(args.repo, args.pr, head=head)
    missing, waived = evidence_waiver(missing, body, ordered)
    if args.body:  # the Acceptance row below starts the watch of a plan, so it waits for the posted text
        for row in missing + waived:
            print(f"pr-landing-gate: TEXT NEEDS {row}")
        print(f"pr-landing-gate: {args.body}: " + ("not ready" if missing + waived else "ready to post; Acceptance is checked once it is posted")
              + ", nothing recorded")
        return 1 if missing + waived else 0
    if not missing:
        try:
            sys.path.insert(0,str(Path(__file__).resolve().parent))
            import obligations
            def acceptance_checks(criteria):
                import guarded_rollback
                import time
                route = guarded_rollback.github(os.getcwd(),'github.read',deadline=time.monotonic()+30)
                facts = obligations.product_ci_receipts(route,args.repo,head,criteria)
                first=pr_commits[0] if pr_commits else ''
                if re.fullmatch(r'[0-9a-f]{40}',first):
                    facts['first_parent']=subprocess.check_output(['git','--no-replace-objects','rev-parse',first+'^1'],
                                                                  text=True,timeout=3).strip()
                return facts
            not_applicable = obligations.product_gate_not_applicable(os.getcwd(), args.repo, head, body)
            if not not_applicable and not re.search(r'^Acceptance plan:', body, re.M):
                pull = gh("api", f"repos/{args.repo}/pulls/{args.pr}")
                not_applicable = (
                    obligations.product_plan_waiver(body, pull["created_at"], merge_ordered(args.repo, args.pr, head=head))
                    or obligations.product_unplanned(os.getcwd(), args.repo, args.pr, pull["head"]["ref"]))
            if not_applicable:
                print(f"pr-landing-gate: N/A {args.repo}#{args.pr} Acceptance: {not_applicable}")
            else:
                # Only a successful step counts as executed there, so a failed test reads the same as one that never ran.
                missing += [Seen(m) if "missing trusted executed" in m else m
                            for m in obligations.product_gate(os.getcwd(), args.repo, args.pr, head, body, acceptance_checks)]
        except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            missing.append("Acceptance: product observation could not be armed: "+str(exc))
    for row in waived:
        why = ("standing standard-change policy " + ordered['id'] if isinstance(ordered, dict) else
               "Simon's logged merge order")
        if row.split(":", 1)[0] not in TEXT_LINE_ROWS:
            print(f"pr-landing-gate: WAIVED {args.repo}#{args.pr} {row} (evidence only: {why})")
            continue
        try:
            import obligations
            opened = "row " + obligations.open_missing_line(os.getcwd(), args.repo, args.pr, row.split(":", 1)[0])
        except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
            opened = f"NO row could be opened ({exc}); add the line yourself after the merge"
        print(f"pr-landing-gate: WAIVED {args.repo}#{args.pr} {row} ({why}; add it to the PR text after the merge: {opened})")
    record_result(args.repo, args.pr, head, missing, branch, body, waived, ordered)
    for row in missing:
        print(f"pr-landing-gate: FAIL {args.repo}#{args.pr} {row}")
    if missing:
        return 1
    print(f"pr-landing-gate: PASS {args.repo}#{args.pr}: all {len(SECTIONS) - len(LAYOUT_ONLY) + 3} landing-gate rows present")
    return 0


if __name__ == "__main__":
    sys.exit(main())
