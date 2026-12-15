---
name: ship-update-pr
description: "Bring an existing open PR fully current in one pass: fast-forward reviewer pushes, merge the base in when the PR is behind or conflicting, re-capture a before/after pair for every visible surface the whole diff changes (plus journey clips), remove all old media from the description and workflow-owned evidence comments, rewrite every description section from the current diff and head, handle current feedback, then run the landing gate and the render check. Composes the owning ship skills; restates none of them. Use for \"update the PR\", \"refresh the PR\", \"update the screenshots and description\", \"bring the PR up to date\", \"remove old media from the PR\", \"I want to see all changes on all screens\", or /sk:ship-update-pr."
argument-hint: "[PR number or URL]"
---

# Update a PR: current base, current evidence, current description

Orders a refresh of one open PR. Each stage runs the skill or section that owns it; this file adds
only the order, the whole-diff scope and the old-media removal.

DO run the stages in order on one head. DON'T start the AFTER capture before stage 1's merge and
gates land: `references/screenshot-review.md` § Refresh after the follow-up batch.

## 1 · Bring the branch current

DO `git fetch origin`, then fast-forward the local branch to the PR head before any edit; a reviewer
may have pushed to it. Read the newest PR comment for reviewer notes.
DO merge the base in (never rebase or force-push) when `gh pr view <n> --json mergeStateStatus`
reads `BEHIND`, `DIRTY` or conflicting: this refresh re-captures AFTER on the merged head, which is
the named base change `/sk:ship-check-merge-readiness` § Draft the PR, trial-merge onto current master, merge it in once at merge prep asks for. Resolve every conflict for
behaviour under that section, keep every rule the base introduced (a comment, lint or migration
policy), then run `references/git-pr-deploy.md` § After a push, and after merging the base in.
DO run the affected suites and the project's local gate list (`references/testing-strategy.md`
§ Defects first) on the merged head before stage 2.
TEST: the head carries the current base sha as an ancestor, or the hand-back states the base did not
move; no gate with a local command fails in the first CI run after the merge.

## 2 · Re-capture every changed surface in the whole diff

DO run `/sk:ship-screenshot-changes` over `git diff <current base>...<head>`, the PR's WHOLE diff,
never only the latest follow-up's commits. BEFORE is the PR's recorded evidence-base, shot once and
reused unless the merged main changed a captured surface (`references/screenshot-review.md` § BEFORE is
the PR's original base); AFTER comes from the head stage 1 produced; add a journey clip for every flow
the PR shows.
DO skip this step once Simon ordered the PR merged and every later commit is catch-up only
(`references/screenshot-review.md` § Evidence carries once Simon ordered the merge).
DON'T carry forward a capture from an older head as current; this refresh is the full re-shoot
`/sk:ship-pr` § Rewrite the body when the PR changes requires.
TEST: every changed surface in the whole diff has a pair or a reason line, and every AFTER records
the head sha (the fix for a refresh that re-shot only the last follow-up's screen).

## 3 · Remove all old media

DO replace the description's evidence section in place, never append a second one, and delete every
workflow-owned evidence, upload-only or older-round media comment only after the replacement passes
verification, under `/sk:ship-screenshot-changes` § Post them to the PR. DON'T touch another author's comment.
DO re-record or remove every verification-run video that shows superseded behaviour
(`references/screenshot-review.md` § Verification run videos); never leave one beside its replacement.
TEST: the fetched description holds zero media from an older head, and zero workflow-owned media
comments remain beside the current evidence section.

## 4 · Rewrite the description from the current diff

DO run `/sk:ship-pr` § Rewrite the body when the PR changes: every section re-derived from the
current diff and head (TLDR, Deploy TLDR, Existing accounts, journeys, test matrix head sha,
regression rows, prod data, verdicts), fetch-edit-verify, reviewer lines and bot footers kept.
TEST: the `## Test matrix` heading names the pushed head and no section describes superseded code.

## 5 · Feedback, gate, push, record

DO run `/sk:ship-resolve-pr-comments` on every current comment, then push.
DO run `~/.agents/bin/pr-landing-gate.py --repo <owner/name> --pr <n>` on the re-fetched body and the
`body_html` render check from `/sk:ship-screenshot-changes` § Post them to the PR (every image `naturalWidth > 0`,
every video plays inline).
DO record the result on the pushed head with
`~/.agents/hooks/intent-ledger.sh gate <branch> <sha> PASS|BLOCKED <tier>` at the PR's tier
(`references/testing-strategy.md` § Size the checks to the change).
TEST: the gate record's sha equals the pushed head, the checker prints PASS or each FAIL row is
named, and `git rev-list --count @{u}..HEAD` is 0.
