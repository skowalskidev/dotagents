# Screenshot review and PR evidence

DO produce one private, offline review for the declared scope, using the existing installed capture
stack. Read `references/browser-debugging.md`, `references/testing-strategy.md`, and
`references/user-journey-review.md`; apply `references/ios-simulator.md` to every native capture, for
the parts named in `references/testing-strategy.md` § Native simulator suites. Follow those owners for connectors, auth, source fidelity, ports and device lifecycle.
DON'T install a second framework, alter app DOM to add captions, or replace independent tests with images.
TEST: each capture identifies its source and real UI state, and captions exist only in the report or
in the § PR evidence template bands.

## Refresh after the follow-up batch

Simon's words, 2027-01-02: "fix the pr to update screenshots after my asks automatically before calling things ready becayse i look at prs when you call them ready only to find them being not up to date so i cannot make a decision".

DO check the proposed full SHA with `bin/ship_evidence.py check --repo <owner/name> --pr <n> --head <sha>` before a ready handback. Run `bin/outbound_message.py check-action <reply-file>` before sending an ordinary chat merge ask, too.
DON'T substitute the hosted head for an unidentified proposed head, or use a local picture as hosted evidence. Stop stays silent; the checks happen before sending.
EXAMPLE: a local button and status note at B cannot certify a PR that still shows A, even when A has a valid old evidence package.
TEST: `bin/ship_evidence.test.py` replays this with and without a SHA, plus current, reused, nonvisual and unrelated-thread cases.

DO use the existing worker PR update assignment for stale publication. An unread source withholds readiness; it creates no refresh worker. Existing holds and explicit merge approvals keep their existing owners and scope.

DO use the receipt as an optional alternative to plain PR evidence. To prepare one, run `ship_evidence.py prepare --repo <owner/name> --pr <n> --head <sha> --body BODY.md --proof PROOF.json`, then publish through the existing update route and re-read the hosted result.
DO obtain opaque ask fingerprints for a receipt with `ship_evidence.py asks --repo <owner/name> --pr <n>`. In PROOF.json, map each fingerprint under `asks` to a concrete sentence present in the description. Publish no private ask text or session identifier.
DO record each hosted point in a receipt under `media` with `kind` (pictures or video), `url`, actual capture `head`, capture `at`, render-check `checked_at`, and complete visible/runtime/fixture `paths`. Times are UTC ISO strings or epoch seconds.
DO retain original capture labels. Older receipt points also name their unchanged-source/fixture reason under `reuse`. The checker compares their declared scope against the proposed head. Recheck that each hosted image opens and each hosted video plays after the ask.
DO accept existing plain PR evidence without a new receipt marker when its Test matrix, Screenshots and Verification runs identify the proposed pushed head, each media section contains its own hosted attachment, and prose identifies the actual capture SHA separately for pictures and video. A section head or an unrelated test SHA never identifies a capture after a relevant ask.
DO retain explicit unchanged-source, dependencies and fixture reuse evidence for older captures. For example: “The screenshots were recaptured on `bbbbbbbbbb`. The video and original export ran on `ccccccccc`. The web tree and shared dependencies are unchanged. The fixture produced byte-identical results on the final head.” These statements require an actual Git comparison against the full proposed head for each capture kind.
DO use the same verified hosted comparison in inventory and the check. Its merge base must equal the capture commit and its complete changed-file list must reach the full proposed head. Include visible sibling files, dependencies, fixtures and unknown shared runtime. A divergent, ambiguous, truncated or unread comparison withholds readiness. An unknown capture names its kind and SHA and directs its worker to retake that kind on a known pushed commit. Local-only objects and typed declarations cannot replace hosted proof. A verified short capture SHA resolving to the proposed head needs no older-capture reuse prose.
DON'T treat a timestamp or comment bump as capture proof. For plain evidence after a relevant ask, verify the body edit using `lastEditedAt`, or `createdAt` when GitHub confirms the body has never been edited. Never use `updatedAt`. A new ask after publication still invalidates readiness. Unknown captures withhold readiness without scheduling a stale-media rewrite. Confirmed changes or newer asks retain the refresh assignment. Existing PRs with no relevant asks retain their existing evidence requirements.
DO give `nonvisual` a concrete no-visible-change reason when preparing a nonvisual receipt. Existing nonvisual PRs need no new marker or captures. Their body must still identify the proposed head and follow the relevant ask.
TEST: one complete ask-binding read per inventory batch; unknown scope never launches a refresh; no source or fixture path is omitted from reuse proof. New asks after publication reopen the existing refresh.

Simon's words, 2026-12-16: "i don't think you updated the pr media".

DO refresh screenshot and walkthrough evidence by default when the current ticket's requested
follow-ups, review fixes and required checks are finished, unless Simon explicitly waives it (his merge
order is that waiver, walked by him or not: `references/testing-strategy.md` § A merge order waives
evidence-only rows).
Track one pending evidence refresh in the existing plan. Capture for diagnosis during implementation
is allowed; publish the final evidence only after the whole current batch converges, not after each
fix or checkpoint. Record the final source revision and verify that published AFTER captures show it.
DON'T finish a follow-up batch with screenshots of an earlier UI or a promise to update them later.
TEST: no final publication precedes an outstanding follow-up or required fix in the batch; hand-back
has current verified evidence or Simon's explicit waiver or a concrete publication blocker.

DO run the AFTER capture ONCE, on the final head: after every review, matrix, journey and feedback fix
in the batch is committed, and pushed when the branch backs a PR. Plan the post (surfaces, scenarios,
seed data) from the start; start no AFTER capture before the last fix round lands. When a UI-affecting
change moves the head after capture, re-capture only the surfaces that change touched.
DON'T dispatch the capture in the initial verification fan-out beside review, matrix or prod-data
agents: their fixes change the screen and force a full retake. A BEFORE capture from the base branch's pinned snapshot may run early; recheck runtime equivalence
if the base moves; an interim screenshot Simon explicitly asks to see is never
published as final.
TEST: every published AFTER capture records a source revision equal to the final head or carries
unchanged-point reuse proof, and no AFTER capture started before the last fix commit (the fix for a
capture dispatched beside review and matrix agents, retaken in full after their fixes moved a card
and changed its copy).

DO compare the PR's original base with the current head in the PR body, on every refresh: BEFORE follows
§ BEFORE is the PR's original base, AFTER is the current head. Reuse older raw AFTER takes only with
§ Reuse captures after revision drift; preserve actual capture labels.
DON'T reuse a previous AFTER as the new BEFORE, and DON'T let a follow-up's own delta (old head vs new
head) replace the body's base-vs-head pair: show that delta to Simon in chat, never as a PR comment.

### BEFORE is the PR's original base

DEFAULT: BEFORE means the code before this PR came about: the base the PR was opened on, never a previous
iteration of the PR. Record it ONCE with `python3 ~/.agents/bin/pr-evidence.py evidence-base --repo
<owner/name> --pr <n> --apply` (the first parent of the PR's oldest commit, written as `<!-- evidence-base:
<sha> -->` in the body). Shoot BEFORE screenshots and the BEFORE side of the video from a local production
build at that commit ONCE, keep the raw takes, and reuse them on every later iteration, rebase or merge of
main into the branch; AFTER is retaken only for a surface a later commit changed. Pass `--before-sha <evidence-base>
--evidence-base <evidence-base>` to `pr-evidence.py shots|video|compare`, which refuse any other BEFORE and
any PR commit.
DO re-pin (`evidence-base --repin <new base sha> --apply`) and re-shoot BEFORE only when a main change
merged into the branch alters a captured surface itself (`git diff <evidence-base> <new base> --stat`
against the surfaces in `## Screenshots`, e.g. a new banner from main); state that reason on the
Screenshots opening line. A main merge that leaves the captured surfaces unchanged keeps the BEFORE.
TEST: every `<out>.json`
records `before_sha` equal to `evidence_base` (Simon, 15 Dec 2026: "BEFORE must mean before this PR came
about, not the previous iteration ... the before video and screenshots are made once before the PR and
reused; only the afters change").

### One current evidence set

Simon's words, 2026-12-10: "there should be just the most up to date ones, so also fix the conflict so that it doesn't litter
like that."

DEFAULT: a PR holds exactly ONE evidence set, in its body, for the current head: one `## Verification
runs` section with the ONE comparison video, then one `## Screenshots` section with one BEFORE/AFTER
set per changed surface. A later push REPLACES that set in place; it never appends a second
`## Screenshots` or `## Verification runs` section, and never posts the set, a follow-up delta or an
upload as a PR comment, not even as a fallback: when the body cannot embed media, fix the upload route
(`gh pr edit --attach`, § PR evidence template) and record `blocked: <reason>` in the body. The older
set drops out of the body entirely; its attachments stay reachable through the body's edit history.
DO write the refresh with `python3 ~/.agents/bin/pr-evidence.py one-set BODY.md --new SET.md` (replace
in place, every other byte kept) and clean a PR with `pr-evidence.py one-set --repo <owner/name> --pr <n>
--apply`: it keeps the latest body set, folds the newest evidence comment into the body (width-capped)
when the body has none, then DELETES every evidence comment our agents posted, live or minimized.
NUMBER: 1 Screenshots section, 1 Verification runs section, 1 video per body; 0 evidence comments.
(The fix for a PR whose
follow-up pushes left 4 evidence comments beside the body's set, 10 Dec 2026, and a PR whose evidence
went out as full-width comments, 15 Dec 2026: "there shouldn't be comments, they should be updated PR
description images").

DO reopen that pending refresh if another follow-up arrives before hand-back, or a fix changes the
captured UI after publication. Finish the new work, then replace stale points once. Carry forward
unchanged points only with recorded source/fixture equivalence and their original provenance; never
relabel an old capture as newly captured. Reconcile all visible points against the final diff before
publishing (e.g. a later color correction invalidates the earlier image of that control).
DO re-shoot at a new head only the AFTER points whose surface changed; the rest carry with the head
they were shot on. The body rewrite and its trigger: `/sk:ship-pr` § Rewrite the body when the PR changes.
TEST: every current AFTER point has final-source capture proof or explicit unchanged-point reuse proof;
zero points depict a superseded state as the current result.

### Reuse captures after revision drift

Simon's words, 2026-12-08: "there is no requirement to um, rerecord the videos because, That just slows us down."

DO label media with the actual capture SHA, even when the PR head or base has since moved. Keep the
review target SHA separate. Compare each take's capture revision with that target over the full
runtime footprint (app, assets, build configuration, dependencies and any backend it exercises).
Record `git diff --no-renames --name-only <capture> <target> -- <runtime paths>` and its changed-file list. Reuse when that
runtime diff is empty, or its only changes are test files proven not to supply runtime data. Preserve
the original source SHA, fixture/archive checksum and recording environment. Never relabel old bytes
as a fresh capture. A test seed or fixture change invalidates reuse when it changes the recorded state.
DO keep BEFORE at the evidence-base when main moves; apply this proof between the evidence-base and the new
base, and re-pin plus re-record only takes whose captured surface changed on main. Retain the other raw pairs and proofs,
then rebuild the ONE comparison and timestamp index. A final refresh is not a full retake by default.
`compare` validates this proof using each scenario's `before_sha`, `after_sha` and `runtime_paths`,
keeps actual SHAs in the clip bars, and records target/reuse details in the receipt and written table.

DO record final takes from the production build/static export served locally, with production-shaped
fixtures, rather than a development server. Dev-only loader or full-page-return blanks are not UI
regressions until reproduced there. Capture the production build and fix genuine blanks; never waive
the raw blank-frame gate to hide a development-preview artifact. Record build mode and artifact SHA.
DO let the PR worker write the exact scenario script and fixture tarball with checksums; the Mac worker
resets and records that bundle, returning clips, step/tap logs and capture SHAs. Assign ONE writer per
PR-body section before dispatch. The recorder returns evidence to that writer rather than racing a
second body edit. Use the shared capacity leases: under Mac memory pressure queue, never compete,
and state the queue/recording constraint in the hand-back without asking the reviewer to operate it.
TEST: a moved head/base with identical runtime reuses original labels; a changed runtime invalidates
only its affected takes; capture mode, bundle identity, writer and any memory queue appear in take notes
and the hand-back.

### Evidence carries once Simon ordered the merge

DO keep every video, screenshot, Verification runs section and Test matrix head line as they are once
Simon ordered the PR merged, when each commit after the evidence head is catch-up only: a main merge
(conflicts resolved inside it), a migration renumber, or test, CI and docs files. Re-record nothing.
`bin/pr-landing-gate.py` (`carry_for`, `evidence_carries`) reads his signed order from the decision
ledger and passes the section heads written for the ordered head.
DO capture only the delta when a commit after the order changes what a person sees: the take or screen
that file reaches, with a new head line on that section, never the whole set.
WHY: Simon, 2026-12-08: "after I tell you to merge something ... update the videos or screenshots in the
PR ... that's just a waste of time". TEST: `bin/pr-landing-gate.test.py` evidence carry cases: #1830 and
#1834 (one main merge) and #1833 (a main merge, then an e2e spec and ADR commit) carry; a commit changing
`site/web/app/menu.tsx` does not, naming the file.

## Visible surfaces, and when none exists

DO count as a visible surface every output a person sees that the diff can change: app screens;
server-rendered answers (chat replies, emails, SMS, push notifications); team-facing output (Slack or
bot posts, alerts, admin pages, reports, sweep rows). Trace each changed function to the output it
feeds before deciding; a server, worker or bot file is a surface when its result reaches a person.
DO capture BEFORE on the base and AFTER on the head of the REAL output of each changed surface, on
every PR the ship harness runs on, unprompted: render it through the real code (the app's own chat or
admin screen on local data or a stub provider; the bot's own formatter called on base and head with
one input, its exact text or blocks rendered into a local preview page). Caption output built from
the project's fixtures `replayed from <fixture path>`. Add the scenario to the single comparison video and the verification
run whenever a journey reaches the surface.
DO count a change to the route a person takes between existing screens as a visible change: a
redirect, a sheet or screen that now stays open or now closes, a step added or skipped, an error shown
or removed. Capture each affected scenario's BEFORE clip and still on the base, its AFTER clip and
still on the head, and its verification run.
DON'T give "no new screen", "no new copy" or "reuses an existing screen" as a no-surface reason: the
screen a person lands on is the output (the fix for a payment-path PR whose paywall stopped closing to
sign-in, passed three times as "no new screen or copy").
DON'T post a drawn stand-in: a hand-written mock of a message or screen the code did not produce, or a
text table describing the change. DON'T post to a real channel, send a real message or make a paid
call to get the capture; those keep their send and spend gates.
DO write a no-surface line only when nothing a person sees can differ (pure refactor, test-only, CI
config, metric math whose posted output is identical), under `## Screenshots` and `## Verification runs`:
`No visible surface: <reason>. Checked outputs: <each output compared, and how>` (e.g. `Checked
outputs: the Slack post blocks and the sweep row, base vs head on the run fixture: identical`).
DON'T justify it with "no frontend or UI files changed": that names a file type, not an output.
TEST: a no-surface line on a diff whose server code changes a
member- or team-visible message fails review (the fix for eight PRs passed with "No eligible frontend
surface" while two changed the chat's answer and six the bot's Slack posts).
A server string that reaches nobody is named: `Not shown to anyone:
<file> (<where it goes>)`. A CI bot's footer image is never a picture.

## Discover the complete matrix

DO build this matrix for a Deep-tier change; capture a Light or Standard change at the scope
`references/testing-strategy.md` § Size the checks to the change gives its tier, and record the skip.

DO write the changed-state list at EVERY tier, before the first capture: one row per acceptance
criterion or changed output that alters what a person sees, on every surface and reply type it reaches
(e.g. a first result, a follow-up answer, a partial answer, an error state). Map each row to a
before/after pair, or to a reason line (`unchanged on screen`, `unreachable: <why>`, `covered by
<test>: <why no capture>`). A tier sets viewports, videos and matrix depth, never which changed states
get a pair. DON'T scope the captures to the surface the ask or the report named.
TEST: every row of the list has a posted pair or its reason line under `## Screenshots`; a criterion
that changes a visible output with neither fails the hand-off (the fix for a server change to which
upsell tab a Free member sees, captured on the first result only while the same change newly reached
chat follow-ups and partial answers, found only when Simon asked whether every scenario was captured).

DO default scope to all changed routes and journeys from the diff and acceptance criteria; retain an
explicit whole-app request. Read render branches, permission checks, flags, account and billing state,
then explore the real UI before finalizing the matrix. Inventory each materially distinct implemented
state: empty, full, one-item, large sets, account/role/permission, flags, billing, onboarding, loading,
error/recovery, partial data, offline, filter-zero, overflow/long content, overlays, validation and success.
Define full as representative populated data exercising the surface’s relevant features; distinguish a
true empty account from filtered zero results and unavailable data. Include conditions that hide or
disable UI. Map complete journeys from entry through outcome.
TEST: every source branch or discovered state maps to a case or a named not-applicable reason; no
happy-path sample silently replaces broad scope.
DO add to that scope, at every tier, each existing screen a modified pre-existing file reaches and each
screen reused in a new place beside its original place: `references/testing-strategy.md` § Regression check.
DO caption every captured state with how a real user reaches it and how often: the entry that leads
there and its production count over a recent window (read-only), or `test-only: <why it is shown>`.
When a capture shows a state no happy path reaches (e.g. "you're already a member"
after a paid tap), stop and trace whether real users reach it before posting; a real one is a defect
for this PR, a seeded one is re-captured from the state a user actually meets.
TEST: every posted scenario names its production reach or a `test-only:` reason (the fix for walkthrough
videos whose odd states Simon had to ask about three times: real, test-only, or a regression).

DO derive layout profiles from existing test/device config and CSS media/container query breakpoints.
For each breakpoint b capture b−1, b and b+1 CSS pixels, plus supported minimum/maximum sizes; exercise
container widths in their real parent layout. Record actual viewport width, height and DPR, device
emulation versus physical hardware, browser, theme and locale. If no bounds exist, document
fallback profiles 320×812, 390×844, 768×1024 and 1440×900 at DPR 1 and the reason for those choices.
Treat these as sampled widths, never proof across infinitely many sizes. TEST: every applicable surface
has empty and full cases at every selected supported layout, with long-content cases where meaningful.

DO enumerate applicable supported engines, themes, locales and account states. Fully cross
known critical interactions (permissions × role, billing × account, breakpoint × overflow); use constrained
pairwise sampling only for secondary combinations. Name constraints, omitted combinations and residual
risk in coverageStrategy/exclusions. Keep exclusions and blocked/not-run rows visible rather than
removing required cases. TEST: a sampled matrix never calls itself exhaustive, and each gap has a next action.

DON'T test, screenshot or record enlarged or zoomed text (browser text zoom, 200% text, OS large text
or Dynamic Type sizes) unless Simon asks for it in that task; capture at default text size. WHY: Simon,
4 Dec: "i don't want the zoomed in ones period" after a PR video's 200% text clips were unreadable.
TEST: no case, condition, clip or chapter names an enlarged text size without Simon's ask in the task.

## Capture and review

DO use the project's installed automation first: integrated Playwright when present, existing Cypress
or equivalent next; use Storybook fixtures only as labeled supplemental component evidence. Verify the
installed API before choosing a capture feature. Save a reproducible script or command for each journey.
Reset isolated accounts to the entry state, then perform the actions being demonstrated; do not seed
past the action the walkthrough claims to prove. Label fixture, mocked, copied-production or live data.
Production writes and paid calls retain their existing authorization gates. TEST: another agent can
repeat each case from the recorded conditions and steps without hidden session state.

DO wait for the intended app state, fonts, images and layout to settle; record animation suppression,
frozen time, masks and other capture changes in conditions. Assert both expected visible content and
expected absent content before capture. Inspect every image for clipping, wrong viewport and accidental
loading state. Let AI propose missing cases and classify findings, never silently rewrite expected
outputs, baselines or skips. TEST: captured is separate from pass; a missing image cannot pass.

DO capture every changed surface and journey BEFORE (the base branch or `origin/main`) and AFTER (the
change), screenshots and video both, with the same seeded state, data and viewport. A new surface shows
`n/a: new, no before` in its before slot, never a missing slot. Compose and post each pair through
§ PR evidence template. Record BEFORE on a local or preview build of the base branch with the AFTER's
fixtures, never on the production site: a walk that signs up or pays there writes real data or charges.
TEST: an evidence post with an after but no before and no `new, no before` note, or a before whose
recorded URL is a production host, broke the rule.

DO capture authentic base/head evidence with matching data, viewport and
conditions. Use separate cases with variant `before` and `after`, recording revisions in conditions.
Label any CSS reconstruction `simulated-before`; never present it as a base checkout. Keep original
images unaltered and uncropped in the gallery. TEST: each comparison discloses its source and any mismatch.

### One capture session per batch

DO write the whole shot list first (every surface, state, viewport and side the batch needs), then
capture all of it in ONE session per side: one launch of an isolated instance, every shot taken in it,
retakes in the same session, one close at the end. The isolated instance is never the person's live
window:
- **Web:** one browser context per side (base, head) per run, from one launch of the test browser
  (`browser-debugging.md` § The test browser) or one Playwright script; navigate between states inside it.
- **Desktop app (Herdr, an Electron or native app):** one throwaway instance with its own home or
  profile (Herdr: `HERDR_APP_HOME=/tmp/h-<slug>`, `git-pr-deploy.md` § Test a change to Simon's live
  tools in a throwaway instance), driven by its CLI (`herdr-app do`) and captured by window id, never
  by bringing a window to the front.
- **Simulator:** one boot per batch, per `ios-simulator.md`.
DON'T relaunch, refocus or `open -a` the app per shot, and DON'T capture from or switch the person's
live window or view; a missed shot goes on the list and is retaken in the open session.
TEST: launches per side per capture batch = 1, and zero focus or view changes in the person's live app
during capture (the fix for workers that reopened Simon's live Herdr one screenshot at a time and
switched his view mid-work, 2026-12-04).

### Screenshots as keyframes of the walk recording

DO, when a batch needs both refreshed screenshots and § Verification run videos, record each side's
walk ONCE per platform and take every screenshot of a state that walk shows as a keyframe of that raw
take, not in a second capture pass. Extract at the settled step frame from `steps.json`, full
resolution, PNG, from the RAW take (never the composed `review.mp4`, whose bands and scaling are not
the app): `ffmpeg -ss <step start + wait + 0.5> -i run-<slug>.mp4 -frames:v 1 shot-<n>.png`. These
are § Review, fix and re-record until clean pass 2's step frames: extract them once and use them for
both. Pair base and head keyframes of the same step through `pr-evidence.py shots`, callouts in
keyframe pixels.
DO start the platforms' recordings at once (web, iOS Simulator, Android emulator), each under its own
`bin/local-capacity.py` lease (`references/dev-server-hygiene.md` § Machine-wide capacity); a platform
that gets exit 75 records next, never skipped.
DO view each keyframe and judge it against the step's expected state before it counts as the
screenshot (§ Hand-off check applies unchanged). Re-extract a mid-transition, blurred or loading frame
300 ms later, up to 3 times, then capture that state directly.
NUMBER: keyframe width at least the composed frame width in § PR evidence template (780 px per
portrait side); re-record a narrower take (a web screencast at 1x CSS pixels) at a larger
`deviceScaleFactor`, or capture its states directly.
DON'T run a separate screenshot session for a state the recording shows; capture directly only a state
the walk does not reach (an error branch, a second viewport, a theme the take did not use), in the
same § One capture session per batch.
TEST: a batch refreshing both screenshots and the video has one recording pass per side per platform,
every posted screenshot path traces to a keyframe of that take or to a named direct-capture reason,
and the platforms' recording start times overlap unless a lease wait is logged (the fix for a PR
whose screenshots and video were captured in two serial passes, 2026-12-06).

## Record useful walkthroughs

DO capture each scenario as a matched base/head pair for § Verification run videos. Keep raw takes
separate for diagnosis; publish ONE combined comparison, replacing the separate demo and verification
players. Static visible changes get a brief real-UI comparison too, including Light and Hotfix PRs.
DO sample the first UI, each action and final outcome on BOTH sides. Keep the default scene diagnostic
(`fps=1,select='gt(scene,0.15)'`) and its count in the receipt; below 3, personally inspect meaningful
step frames with clip/sample SHA-256, timestamps, observed states, reviewer and verdict. Static copy
or style cases need only their honest arrival and readable result, not invented interaction.
DON'T count cursor blinks, compression noise or differing hashes as meaningful states. Keep ambiguous
or missing states blocked, re-review changed bytes, and preserve blank-frame checks on raw inputs.
DO record an external page itself or end the script at its last in-app hand-off and disclose the limit.
A blank-screen fix may declare `before_blank` with its reason; the AFTER input stays fully gated.

DO run every automated playback check, local or on the posted comment, in a browser that decodes the
clip: branded Chrome (`chromium.launch({channel:'chrome'})`) for MP4/H.264, because open-source Chromium
builds ship without proprietary codecs, or record and verify VP9/WebM. Prove the harness first: one
known-good local clip plays in the same browser through the same play action. Start playback with a
click on the video's centre or focus plus Space; a click at a fixed native-controls offset can miss
the play button. NUMBER: every posted video shows advancing `currentTime` and differing first and last
frames. TEST: the verification record names the browser channel, its version and the control clip's
result. Zero videos played while metadata loads, or a failing control clip, is a verifier defect, not a
media defect (the fix for a 66-video check where every clip timed out while all 79 images decoded).

DO also add video for transitions or motion outside a journey when the installed stack supports it.
Explore first, save the explicit replay, reset state, then record a deliberate pass. Preserve findings
from exploration even when the final recording succeeds. In Playwright use
its supported video configuration or feature-detected `page.screencast`; retain successful demo videos,
not only failures. Match recording size to viewport, finalize by closing the context or stopping the
recorder, then inspect playback from first to last state and check readable labels.
DON'T turn on Playwright's on-video text (`screencast.showActions`, `showChapter`, `showOverlay`, or
the video config's `show`); a caption belongs in the band above the frame. TEST: an inline video
plays the actual replay, not exploration or an unfinished file, with no text drawn over the UI.

DO put a caveat of at most two sentences beside each clip showing an injected error or test-only end
state. Name that state and the verified recording environment. Check the capture setup and network
evidence before calling an error injected or stating `not production` / `no live actions`; a local
page URL alone is not proof. For a verified offline recording, e.g. "Local mocked test, not production.
The final timeout was deliberately injected; no live actions occurred during this recording."
Keep genuine or unexplained failures visible as findings; state uncertainty when provenance is unknown.
TEST: the caveat identifies the demonstrated state and its evidence-backed scope, without implying
production is bug-free or dismissing an unverified error as a test artifact.

DO record simulator video with `xcrun simctl io <udid> recordVideo` under the native simulator owner's
slot rules for every native journey the stage records; apply the same verify-it-plays check.
Stop it before any AXe tap (`references/ios-simulator.md` § Drive and capture: a live recording blocks AXe taps).
DO keep each recorded take light per `references/ios-simulator.md` § Light capture for before/after takes.
Use keyframes and record the missing video capability when the installed tool cannot record; do not
install a second recorder. Keep traces as optional investigation evidence,
never call a trace an executable replay. TEST: native scope and ownership remain intact, and no recording
process survives hand-back.

## Verification run videos

Simon's words, 2026-12-15: "use the iPhone emulator to record videos of the before and afters."

DO ship ONE side-by-side before/after review video on every PR with a visible change, at every tier.
Left is the base build, right the final clean head. Use the same viewport, theme, persona, reset seed,
inputs and equivalent steps. Record local or preview base builds, never production. List and explain
new steps or absent base behaviour instead of pretending two different states are equivalent.
DO delete `node_modules` and `.next` from a copy you made for a capture (base or head, evidence folder too)
right after its last picture; the pictures and the source stay. TEST: no evidence folder of a finished
capture holds a `node_modules` (29 Dec 2026: eleven copies took 13 GB and filled a server's disk to 89 %).
DO order scenarios CHANGED (new/fixed behaviour and acceptance questions), AFFECTED (other flows
through touched parts), UNCHANGED (representative existing happy paths proving no regression).
Include each question from the ask and the changed happy paths end to end; name unrun scope explicitly.
DO begin with a short title card listing all scenarios and tags. Above EACH clip keep its scenario,
CHANGED / AFFECTED / UNCHANGED tag, BEFORE/AFTER and actual base/head shas. Put step captions in that
bar, never over controls. Text tags carry meaning without relying on red/green colour alone.
DO use `bin/pr-evidence.py compare`, the shared composer. It aligns corresponding step boundaries,
keeps both sides real time, and holds the faster side's outcome while the slower completes. Preserve
raw app waits and report their lengths; never independently speed up the two sides to fit a target.
The held side's bar prints its own time and the hold (`7.7 s real, then held 5.0 s`), so a faster side never looks as slow as the other.
Source: 2026-12-04, a side done in 7.7 s was shown for 12.7 s.
The JSON step intervals cover each entire take without gaps, including arrival and final outcome.
DON'T conceal app slowness. Speeding up recorder-only waits can help a long review, but fix unnecessary
script waits first. Keep the default real-time video; any explicitly requested edited edition must
label speed/cuts and retain the raw timing receipt. It never replaces latency evidence.
DEFAULT: 3-second title, 5-minute review budget, 9.5 MB upload budget, H.264/yuv420p with faststart.
These are local defaults, not GitHub duration limits. Keep all required scope; exceed a declared
review budget with a written reason, or lower encoding width only while text remains readable.
[GitHub documents](https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/attaching-files) 10 MB video uploads for free repositories and 100 MB for paid repositories, with
membership/collaborator restrictions above 10 MB; its attachment page states no duration cap.
Verify the repository's actual allowance before raising `--max-mb`. Never split into many players.
DO retain screenshot pairs only where the landing gate or a precise static/design assertion needs
them; keep capture coverage and local frame samples. Video is optional proof for the merge decision,
not homework: ALWAYS provide the written per-scenario verdict table. Never ask Simon to watch,
timestamp, or walk anything to discover whether it passed.
TEST: one playable inline comparison, all scenario verdicts and timestamps, no separate run embeds.
The landing gate rejects missing/duplicate video evidence, missing verdicts and stale head labels.

### Compose once

DO write a JSON manifest with `scenarios`; each item has `name`, `kind`, `before`, `after`, `expected`,
`observed`, `verdict` (PASS or BLOCKED), actual capture `before_sha` / `after_sha`, and `steps` in order.
File paths are relative to the manifest. Set `runtime_paths` on the manifest or scenario to the full
runtime footprint; the conservative default is the entire repository (`["."]`). Test-only drift is
accepted only with unchanged fixture state. The CLI before-sha names the current comparison base;
per-scenario capture SHAs may be older only with the recorded runtime-equivalence proof.
Each step has `caption`, `before: [start_seconds, end_seconds]`, `after: [start_seconds, end_seconds]`.
Intervals start at zero, are contiguous and cover the whole raw clip. Record semantic boundaries
from the driver's step log, never guess equal percentages. For taps supply `before_taps` and
`after_taps` paths, or `no_taps` with the real reason (e.g. a static typography comparison).
`compare` refuses a take in which nothing moves for more than 2 s. DO give that step `app_wait: "<what the app was doing>"` when the
app itself waits; at the end of a take only the BEFORE side may have one.
DON'T use it for a pause of the script: take the recording again. Read-backs and other calls run after the recording stops.
TEST: `bin/pr-evidence.test.py` (`test_compare_refuses_script_stills`). Source: 2026-12-04, five videos ended on a pause of 2.5 to 3.5 s.

```sh
python3 ~/.agents/bin/pr-evidence.py compare --manifest .context/verification-runs/scenarios.json \
  --repo . --before-sha "$BASE" --evidence-base "$BASE" \
  --out .context/pr-evidence/review.mp4  # BASE=$(pr-evidence.py evidence-base --repo R --pr N --apply)
```

Expect one MP4, `review.mp4.json` with provenance, chapters and hash, and `review.md` with the written
scenario verdicts and timestamp index. The generated Playback/Findings placeholders are NOT proof.
Review the exact output and replace them with measured results before posting.
DO keep embedded MP4 chapter metadata AND the plain `mm:ss` index in the PR body: inline players may
ignore chapters or timestamp links. Don't promise GitHub supports either as clickable seeking.
DO use outline-only diff highlight boxes on retained screenshot pairs when the change is subtle.
Don't add automatic moving boxes that hide text or imply a pixel diff was verified when it wasn't.
Accessibility: readable high-contrast text, step captions without narration dependency, no flashing,
and the full written Steps / Expected / Observed / Verdict table beside the optional video. A video
does not prove keyboard, screen-reader or Reduce Motion behaviour; test those separately when touched.

### Plan the scenarios first

DO read each scenario's required tier, switches and fresh-vs-existing account from the one
`.context/scenario-preconditions.json` table. Apply `testing-strategy.md` § Human-driven sessions,
Scenario preconditions before every screenshot walk or verification run, and before any step handed
to Simon. Save the checker receipt with the take's notes; after a mutation collect fresh evidence.

DO write `.context/verification-runs/plan.md` before the first recording, one scenario per main happy
path, 0 to 100 (e.g. a new visitor opens the start page, signs in with the local test code, picks a
plan, pays with a test card and lands on the unlocked screen). Each scenario holds its name (2-6
words), the one-line description used in its band and PR block, the numbered step script (action and
expected visible state), the seed it needs, the viewport, the outcome, and each paid dependency with
its free substitute.
DON'T record before every scenario has a step script and a seed.
TEST: every posted run maps to a plan row whose steps all appear in it, in order.

DO prove each CHANGED scenario's change is visible before recording it: capture one base and one head
still of the changed step at the plan's viewport and theme, then run `python3 ~/.agents/bin/pr-evidence.py
visible --before base.png --after head.png --width <compare --width>`. It exits 1 when nothing differs or
the changed box is under 24 px a side or 0.1% of the frame at the video's size; then change the viewport
(narrower, zoomed), the theme (where the change contrasts) or the region (crop), record the choice in
the plan row, and re-run until it exits 0. Use its printed box as the callout. TEST: every CHANGED row
in plan.md carries a `visible:` line from this run (the fix for several evidence videos recorded at a
size where the change could not be seen, 2026-12-11).

### Seed so every screen shows its success state

DO seed only what a real user would find already there: the catalog, prices and offers so every
paywall renders priced, availability, supplier and model responses, and the account history a
returning-user journey assumes. Drive every step the video shows through the UI (§ Capture and
review: never seed past the action being proved).
DO make the run look like production: the production build (the project's build and start commands,
never the dev server, so no framework dev indicator or error overlay), realistic names and values
(a full name, a real city pair, a plausible price), production copy and live feature-flag values.
DON'T show a test banner, debug panel, placeholder value (`test`, `lorem`, `$0.00`, `foo@bar`) or an
error, empty or unavailable state caused by missing seed data. A third-party test-mode marker the app
cannot remove (e.g. a payment provider's test badge) stays and is named in `Not covered`.
DO treat every real app error, slow step or flake that appears on seeded success data as a finding
for § Review, fix and re-record until clean. DON'T hide it by changing the seed, a stub or a
test-only code path.
WHY: an error from missing test data is not realistic; one from the app is what Simon is testing.
TEST: no posted run shows an error, empty or unavailable frame, and no fix-loop commit touches only
seed, stub or test-only code to make an app finding disappear.

**DO compare every recorded state with its production shape before any before/after screenshot or
video is posted**, one row per state in the take's notes and in the PR:
`State | A real user sees (prod) | Recorded | Match`. Take "a real user sees" from the code's own
render condition plus a read-only production read of the same cohort, e.g. the fare board renders
when `rows.length > 0`, and a paying member's stored search has rows. Take "Recorded" from the seed or
the frame. Any `no` gets a re-seed from real local data and a re-record before posting. A test artifact
nothing can remove is named on the `Not covered:` line. Simon, 2026-12-03: "as close to the actual end
production states as you can get it to, which in most cases should be one-to-one, so that I can more
quickly approve PRs". Practice: snapshot data is deterministic but realistic, reusing the app's real
test data rather than placeholders ([Chromatic, visual testing with Playwright](https://www.chromatic.com/blog/how-to-visual-test-ui-using-playwright)),
with only volatile values masked ([Playwright snapshots](https://playwright.dev/docs/test-snapshots)).
TEST: every posted take has the table with all rows `yes`, or a named `Not covered:` artifact
(the fix for an after-video whose seeded search had `rows: []`, so the chat showed no fare board while
real members keep stored rows, and Simon could not judge the fix).

### Spend nothing

DEFAULT: zero paid calls. Use free test modes (payment provider test keys and test cards), the
project's local test sign-in code, stubbed model and supplier providers, and seeded responses. Run a
paid call only when no free path exists AND Simon gives a per-call yes under `rules/spend-approval.md`;
otherwise skip that step, record the rest of the run, and name the step and its rough cost in
`Not covered`.
TEST: the run log records `paid calls: 0`, or each paid call traces to its per-call yes.

### Record it raw

DO record each scenario as one continuous take from a fresh browser context at the product's primary
viewport (default 390×844, § PR evidence template). Read the installed version (`npx playwright
--version`): at 1.59 or later wrap the run in `page.screencast.start({ path, size })` and
`page.screencast.stop()` (1.64 adds `fps`); below 1.59 use the context's `recordVideo: { dir, size }`
and close the context to save the file. Set `size` exactly equal to the viewport: frames arrive at the
CSS viewport size and are never upscaled, so a larger `size` pads the canvas grey. For a crisper video
raise the viewport or `deviceScaleFactor`, never `size`.
DO start every take from a reset seed: a reset script per persona restores the account, its records
and every per-account one-time state (an intro already seen, a reward already claimed) before each take.
DO record only while the 1-minute load average is at or under the core count, and retake a clip recorded
above it before reading a defect from it (the fix for blank logos in a clip recorded at load 117 that quiet
retakes did not show).
DO drive each step at human pace: web-first waits (`await expect(locator).toBeVisible()`), typing
through `locator.pressSequentially(text, { delay: 50-90 })`, one fixed 1 s pause after each screen
settles and a 1 s pause after the outcome. Drive every control a human would use (e.g. tap a Stop
button the moment it shows), so every wait in the video is the app's own.
DO wait on an element that appears only after the event (the button the result reveals), never on
text the screen already shows (a label containing the result's words matches before the event).
Navigate onto a third-party hosted page with `waitForURL(url, { waitUntil: 'commit' })` (the default
`load` hangs there), and tap a perpetually animated control with `click({ force: true })`.
DO log each step's start offset and its wait (action to expected state) in milliseconds to
`steps.json`; log every console error, every paid call and every response of 400 or above with host,
path, request action, response body, page URL and time to the run log, and label each response
`app` or `third-party` (a hosted payment page's own captcha or wallet errors are third-party). Install
`unhandledRejection` and `uncaughtException` handlers that save a screenshot, the last 40 requests
and the browser log before the harness exits.
DON'T trim, cut, speed up or reorder any raw take, waits and loading included; DON'T add `screencast.showActions`, `showChapter`, `showOverlay`, the video config's `show`, or any
other text over the UI; DON'T pause longer than 1 s anywhere: a still over 1 s that the script made is
a recorder defect, fixed in the script.
DO show where every touch lands. While driving, append each touch or click to `taps.json` as
`{"t": <s since the recording started>, "x": <px>, "y": <px>}` in the raw clip's pixels, plus `"x2"`, `"y2"`
for a swipe's end. On web, take the point from the target's bounding box centre (or the mouse position)
and the time from the recorder's start. On iOS, use the XCUITest coordinate times the device scale,
stamped against `recordVideo`'s start; on Android, the tap's screen point. Pass the file as `--taps`.
`pr-evidence.py run` draws a white tap ring at each point for 0.45 s, and a swipe's end too. It refuses a
run with neither `--taps` nor `--no-taps "<why>"`. A marker is not text, so the no-text-over-UI rule
stands. Why the composer draws it: the iOS Simulator's own touch indicators (`ShowSingleTouches`) do not
appear in `simctl io recordVideo` ([Maestro](https://maestro.dev/blog/showing-tap-indicators-on-ios-recordings),
[Apple Developer Forums](https://developer.apple.com/forums/thread/651405)). Android's Show taps
(`adb shell settings put system show_touches 1`, [Android developer options](https://developer.android.com/studio/debug/dev-options))
and Playwright's `screencast.showActions` point marker ([Playwright screencast](https://playwright.dev/docs/api/class-screencast))
each cover one platform. One composer marker covers all three the same way. Simon, 2026-12-03: "they
should have a clear indication of what is being done, i.e., where the touch is being made".
TEST: every posted run with a touch shows a ring at each one (the fix for PR videos where a side menu
opened and Back was pressed with nothing showing where).
DO retain raw takes and compose only the final paired review with § Compose once. Keep tap markers
and step captions in the shared composer. Diagnose still stretches on raw takes with the existing
`run` command when needed; its extra single-run output stays local, never a second PR embed.
DO rehearse the script headless before the first take. DON'T re-take a run hoping a flaky step or a
slow wait passes the next time: it is a finding, and the next take follows its fix.
TEST: the first contact sheet shows the UI filling the whole canvas with no grey padding, the first
step frame shows the whole caption, the comparison receipt accounts for every raw interval and alignment hold,
and the run log lists every take with the fix that preceded it.

### Review, fix and re-record until clean

DO review every take in two passes and write each finding as `mm:ss` · screen · what went wrong or
looked off · potential fix (file or component when known):
1. **Contact sheet, end to end.** `python3 ~/.agents/bin/media_read.py run-<slug>.mp4` (every change of scene and at least
   one picture in 2 seconds, with number and time, readable); view every sheet.
2. **Per screen, full resolution.** One frame at each step start + 0.8 s from `steps.json`
   (`ffmpeg -ss <t> -i run-<slug>.mp4 -frames:v 1 step-<n>.png`), montaged 4 per image and read at
   full size; check copy, layout, cut-off text, every number against the seed or database, loading
   flashes, and the run log's console errors and failed requests. Check each screen for these
   recurring in-scope bug classes:
   - a screen drawn before its data arrives: it needs a same-size placeholder, and the actions that
     need that data stay disabled until it exists;
   - state-specific wording kept on the first screen of a step but lost on its second (e.g. a code
     screen after a phone screen);
   - a provider-branded label (a wallet name) shown before the capability is known; derive it from a
     synchronous capability check;
   - a prefetch for a paywall firing for a user who cannot meet it (an already-paid member);
   - two client requests racing to create state for one customer; the client issuing both sequences them.
DO measure a suspected visual gap before building a fix: the engine's blank gate for blank frames (it
fails a raw clip with a blank stretch of 0.5 s or more, or a blank last frame, in any colour), its still
list for frozen ones. Under 0.5 s followed by the screen's own transition is no finding.
DON'T measure blank frames with `blackdetect`, negated or not: it finds only near-black (or near-white)
frames, so a grey blank screen passes. Blank means ink share below 0.05% (§ Hand-off check), whatever
the colour (the fix for an AFTER clip ending on 5.5 s of light grey that blackdetect and the Story row passed).

| # | Check | Pass when |
|---|---|---|
| 1 | Story | The first frame is the user's first screen, every scripted step appears in order, the last frame shows the outcome and is not blank |
| 2 | Band | It names the scenario, matches the PR description line and shows the whole caption on one line |
| 3 | Success data | No error, empty, unavailable or placeholder frame |
| 4 | No redundant state | No screen repeats without a step between, and the script has no back-and-forth |
| 5 | Waits | No app-caused wait over 2 s in `steps.json` or the engine's still list |
| 6 | Screens | Copy, layout and numbers are right on every step frame, with no cut-off text or loading flash |
| 7 | Clean log | Zero console errors and zero `app` responses of 400 or above; each `third-party` one named; paid calls 0 |
| 8 | Plays | Duration above 0 and the browser playback check in § Record useful walkthroughs passes |

DO fix each finding, then re-record the WHOLE run and review it again; loop until a take has zero findings:
- An app bug or broken-looking UI inside the change's scope: fix the code with the smallest change
  and a test that fails without it, one commit per fix, staging whole files by path.
- A script or seed defect (a wrong selector, a missing seed row): fix the script or seed.
- A flake (a step that fails in some takes): reproduce it 5 times on fresh state with requests logged,
  forcing the timing that triggers it (e.g. delay the data the screen waits on), name the cause, then
  fix it under the matching line above. A fix that trades an error for a wait reports the new wait's length and screen.
- Outside the change's scope: list it under `Outside this change:` with its potential fix; it does not
  hold the loop. Carry it to a verdict per `references/code-best-practices.md` § Scope discipline.
DO push each fix commit when the branch backs a PR, and re-capture the screenshot points it touched
(§ Refresh after the follow-up batch).
DO stop the loop for a scenario when one finding survives 3 fix attempts or needs a product decision
(copy meaning, pricing, legal, design direction). Post that run marked `blocked: <finding>` with its
open findings and name the decision in the hand-back.
DO, when a take is clean, hand its contact sheets, step frames and run log to an INDEPENDENT reviewer
(a fresh-context subagent, or the orchestrator when a subagent recorded) with the checks above. Any
finding it returns restarts the loop. Tell Simon a run is ready only after both passes and that
review report zero findings.
TEST: every posted run that is not `blocked` has zero findings from the recorder's two passes and the
independent review on its own frames, and each `Fixed during review` item names a commit on the
branch whose test fails without it.

### Post under `## Verification runs`

DO post under `## Verification runs (head <sha>)`, its own section placed directly ABOVE `## Screenshots`
(the gate's Verification runs row fails any other order), using the screenshot skill's attachment route:
- ONE inline comparison player, once in the PR body, never another copy under Screenshots or comments;
- a `Scenario | Kind | Steps | Expected | Observed | Verdict | Time` table, in video order, one row
  per scenario, including blocked cases; `Time` is its chapter's `mm:ss` offset;
- `Playback: PASS` with browser channel/version, known-good control result, advancing currentTime,
  final uploaded URL, video SHA-256 and base/head shas; a link or loaded metadata alone never passes;
- `Findings:`, `Fixed during review:` (fix shas or none), `Not covered:` and primary `Sources:` lines;
- the production-shape table for every recorded state, and any injected/offline caveat beside its row.
DO paste the composer's table and timestamp index, then replace placeholders with verified findings.
Use the local `![](review.mp4)` as its own paragraph with `gh --attach`: [GitHub CLI](https://docs.github.com/en/github-cli/github-cli/attaching-files-with-github-cli)
replaces the whole local reference with the uploaded URL, which renders as a player. Verify the fetched
body has that bare URL or an inline video element, not a manually retained Markdown image URL.
Fetch the final body and verify exactly one player plays in a decoding browser, including seeking
across the title, each scenario boundary, action and last outcome. Reuse the control-clip check in
§ Record useful walkthroughs. Replace old separate players when refreshing; retain their raw artifacts.
DON'T post an earlier take or hide an open finding behind a PASS. A BLOCKED scenario blocks ready.
TEST: a merge decision is possible from the written table alone; watching the video is optional.

## PR evidence template

DO build every before/after image and video posted to a PR with `bin/pr-evidence.py`, the one template
every run reuses, so evidence looks the same on every PR:

```sh
python3 ~/.agents/bin/pr-evidence.py shots --before B.png --after A.png --pr <n> \
  --before-sha "$BASE" --evidence-base "$BASE" \
  --before-caption "<what happens on the base>" --after-caption "<the result on this PR>" \
  [--context "<shared action>"] [--before-callout x0,y0,x1,y1] [--after-callout x0,y0,x1,y1] \
  --out .context/pr-evidence/<point>-<platform>.png
# For the ONE posted video use compare, documented in § Compose once.
```

DEFAULT: capture clean, unannotated frames; the engine adds everything else. A red BEFORE band titled
`BEFORE  <base>` (default `main`) and a green AFTER band titled `AFTER  #<n>` sit STACKED ABOVE their
frame, each with a one-line caption: what happens on the base, then the result on this PR. Callouts
are outline-only rounded rectangles around the change, red on before and green on after, given in
source pixels (`getBoundingClientRect()` x device pixel ratio).
DON'T overlay a caption on the UI, inject a DOM banner or ring `<div>`, or hand-roll a PIL/ffmpeg
compose: an overlaid label hides the interface it explains (the fix for a side-by-side clip whose
labels covered the app header).
NUMBER for `shots` and the diagnostic `video`: portrait frames side by side, 780 px each, 40 px gap,
150 px bands; landscape frames stacked,
1280 px wide, 30 px gap, 130 px bands; title 44 px, caption 30 px, at most 60 characters. Video: each
diagnostic `video` side plays 10-15 s (speed factor = duration / target, default 12 s, never slowed), holds its final
state 4-5 s (default 4.5), the shorter side holds its last frame so both end together; H.264,
yuv420p, `+faststart`.

DEFAULT for a change that INSERTS a step or screen into a flow: post a sequence, not a pair. BEFORE row: the
screen before the insertion point, then the screen that followed it on the base. AFTER row: that same
screen, the NEW step (`--after-callout`, x offset by one frame width), then the same following screen.
Join each row's frames with `ffmpeg -i 1.png -i 2.png -filter_complex hstack=inputs=2 row.png`
(`inputs=3` for AFTER), then pass the two strips to `shots --layout stack`: two stacked rows.
DON'T pair the following screen against the new step: a reviewer reads it as the new step replacing that
screen (the fix for an optional step added after sign-up, posted as "thanks screen vs new step").
TEST: a PR that adds a step shows, on the AFTER side, a frame of the screen that follows the new step.

DO put retained static pairs under `## Screenshots`. When no separate static assertion needs a pair,
write `Comparison video: see Verification runs above`. Light keeps its gate-required pair.
DO post one viewport per state by default: the one the change targets, usually mobile 390px. Add the
other viewport only when its layout visibly differs, as its own group whose one line says what differs. DON'T post a
desktop and mobile pair that show the same thing, and prefer a video over a screenshot for anything
that changes over time (the fix for a PR body of 25 near-duplicate desktop/mobile images).
**DO size every image posted to a PR by frame type, in the `<img width>` written after upload:** a single
mobile or iOS frame `width="300"`, a side-by-side phone pair `width="600"` (two 300 px phones), a desktop
frame or stacked desktop pair `width="800"`. A Markdown image (`![alt](url)`) renders a 1206 px phone
capture at the full column width, so no PR body keeps one after the upload step (the fix for a widget
PR whose 23 phone and gallery frames each filled the reviewer's screen, three days after the 300 px
rule for mobile frames was written for the offline report).
TEST: the fetched `body_html` has zero `<img>` without a `width`, every mobile or iOS frame reads 300 (600
for a pair), and `grep -c '!\[' body.md` over image lines is 0.
Videos keep GitHub's player; only stills carry the cap.
**DO write those tags with `python3 ~/.agents/bin/pr-evidence.py size-images body.md --width <300|600>`**
(alts naming Desktop get 800): it HTML-escapes each alt, and a raw `"` in an alt ends the attribute, so
GitHub shows the whole tag as text (the fix for 2 of 17 PR images whose alts quoted UI copy).
TEST: `body_html` renders at least one `<img>` per image the body posts; the gate names the difference.
DO lay out `## Screenshots` in the PR description, never a comment, exactly so:
1. One opening line for the whole section: viewport and device, `BEFORE is <base> <evidence-base sha>`,
   `AFTER is head <sha>`. No per-image repeat of any of it.
2. One `### <variant or state>, <what it shows>` heading per state, wrapped in `<!-- point:<id> -->`
   markers; under it at most ONE short line, only for what the images cannot show (`Pixel-identical
   to main`, a deviation Simon accepted), never a restatement of the heading.
3. Then that state's images in one row, same width (300 per phone frame, `size-images`), no labels or
   prose between them: a composed before/after pair (`shots` above) for one changed screen, or, when
   a variant spans several screens, one frame per screen in the SAME screen order in every group so
   the rows line up as columns. Group by variant, never by screen.
4. Each alt reads `<screen> <variant>, <device>`.
5. Verdicts live in the Verification runs table, never under an image.
Generic example:

```md
All at 393x852 (iPhone 16), phone. BEFORE is main `1a2b3c4`, AFTER is head `5d6e7f8`.
### Plan cards, unchanged and shared
Pixel-identical to main in all three.
<img src="<url>" width="300" alt="Monthly plan cards, phone"> <img src="<url>" width="300" alt="Yearly plan cards, phone"> <img src="<url>" width="300" alt="Lifetime plan cards, phone">
### Variant B, compact header
<img src="<url>" width="300" alt="Monthly compact header, phone"> <img src="<url>" width="300" alt="Yearly compact header, phone"> <img src="<url>" width="300" alt="Lifetime compact header, phone">
```
**DO show whose words each change answers when the PR answers a report** (QA, a teammate, a customer),
unprompted. Under that state's `###` heading the one text line is the reporter's sentence, verbatim, in
quotation marks, linked to their message: `QA: ["<their words>"](<message link>)`. Copy it from the message,
never from memory or a summary. Each reported point the PR fixes gets its own heading, quote and
before/after pair; a point with no visible surface puts its quote in that row's `Why` cell in `## TLDR`.
DO close `## TLDR` with one `Not followed:` line per reported point the PR leaves out: the quote, then the reason.
DO leave out names, emails and health or payment details when the repo is public. WHY: a reviewer may
not be able to open the link, so the body carries the words
(https://google.github.io/eng-practices/review/developer/cl-descriptions.html).
TEST: count the report's points; each has a linked quote beside its evidence or a `Not followed:` line
(Simon, 2026-12-17, on a QA fix PR: "add the screenshots to all the changes in the pr and the verbatim
quotes from her message which they address").
TEST: one opening line names both shas; every `###` under `## Screenshots` holds at most one text
line, then only `<img>` tags of one width, alts ending in the device; groups list screens in one order
(Simon, 2026-12-09, on a variant PR laid out this way: "this one has nice pr layout").
Put the ONE comparison player only under
`## Verification runs`, directly above `## Screenshots`, never inside a collapsed `<details>` (rule:
`/sk:ship-pr` § The rest of the body). A new surface posts its AFTER frame alone, its alt naming
`new, no before`; a device without evidence shows `not run: <reason>` or `blocked: <reason>` in
place of its image. Feature-detect `gh pr edit --attach` and use
`gh pr edit <n> --body-file body.md --attach <png> --attach <mp4>` when supported; apply the
screenshot skill's attachment fallback; evidence never goes in a comment. Verify through `/sk:ship-screenshot-changes`'s VERIFY checks: each image URL returns 200 `image/png` with
nonzero size and each video is served as `video/mp4`, then the browser playback checks still decide.
TEST: every posted pair shows both bands above its frames and no caption over the UI, every `<details>` in `body_html` carries `open` (GitHub's own video wrapper is one), every affected
scenario appears in the ONE comparison video and written verdict table, no two posted images show the same
state at two viewports without a stated layout difference, and `python3 ~/.agents/bin/pr-evidence.test.py` passes.

## Build the review

DO save a JSON manifest and captures under a private workspace `.context/` directory. Render with:

```sh
python3 ~/.agents/bin/screenshot-report.py .context/screenshot-review/manifest.json --output .context/screenshot-review/review.html
```

DO use schemaVersion 1 and the following shape (illustrative unrun case, not product evidence):

```json
{
  "schemaVersion": 1,
  "title": "Changed account screens",
  "scope": "Changed /items route and create-item journey",
  "coverageStrategy": "Empty/full at selected layouts; list breakpoints, critical crosses and secondary sampling here",
  "exclusions": [],
  "columns": [
    {"id": "web-desktop", "label": "Web desktop"},
    {"id": "web-mobile", "label": "Web mobile"},
    {"id": "ios", "label": "iOS"}
  ],
  "run": {
    "revision": "source revision",
    "dirtyFingerprint": "clean or hash of working changes including untracked source",
    "timestamp": "ISO-8601 timestamp",
    "environment": "isolated local preview",
    "dataMode": "fixture"
  },
  "cases": [{
    "id": "items-empty-small",
    "point": "Items: empty list",
    "column": "web-mobile",
    "surface": "Items",
    "route": "/items",
    "account": "new member fixture",
    "variant": "after",
    "conditions": ["Zero items; member permission; feature enabled"],
    "steps": ["Reset fixture", "Open /items"],
    "expected": "Empty message visible; item rows absent",
    "observed": "Not executed",
    "viewport": {"width": 390, "height": 844, "dpr": 1},
    "browser": "Chromium, record installed version",
    "theme": "light",
    "locale": "en-US",
    "deviceMode": "emulated CSS viewport",
    "captureStatus": "not-run",
    "reviewStatus": "not-reviewed",
    "reason": "Capture pending",
    "nextAction": "Run saved capture script"
  }]
}
```

DO create one case per scenario × viewport × variant, with a unique alphanumeric/hyphen/underscore id.
Use captureStatus `captured|blocked|not-run|not-applicable` and reviewStatus `not-reviewed|pass|finding`.
Captured cases require `image`; all other capture statuses require `reason` and `not-reviewed`.
Attach optional `video` and `trace` paths to the relevant case. Resolve asset paths relative to the
manifest directory; only contained local PNG/JPEG/WebP, MP4/WebM and ZIP files are accepted, at most
100 MiB per asset and 256 MiB total per report. Split larger runs into explicitly scoped reports with
a common index retaining all cases; never omit evidence silently. Record review assertions and findings in expected/observed, and the next action in
every case.

DO group evidence by the POINT being shown, never by viewport or platform. `point` is the scenario or
claim in plain words (e.g. "Chat card: Advertiser disclosure open"); `column` is one id from the
top-level ordered `columns` list (web desktop, web mobile, iOS, any other size or platform captured).
Render each point as a heading and shared explanation ABOVE its own screenshot table. Repeat
heading → table for every point; reserve table columns for platforms/sizes, with no Point or
description column. Use one cell per declared column in the same order for every point. Each
cell holds that column's screenshots and videos, each case keeping its own conditions above its image;
before and after sit side by side inside that cell, before on the left; extra breakpoints stack. Every point needs at
least one case in every declared column: a platform or size the point does not cover gets a
`not-applicable`, `blocked` or `not-run` case whose `reason` shows in the cell, never a dropped cell
and never a separate list. Mobile and iOS images render at most 300px wide, desktop at full cell width.
TEST: rendering fails when a point lacks a case for any declared column, and N points produce N separate heading/table blocks with no text-only column. TEST: invalid status, duplicate id, missing evidence or unsafe path fails rendering clearly.

DO inspect the generated report in the available browser: TLDR table first (one row per point, one
status cell per column), then each point heading above its own gallery table (all cases inline in their platform
cell), conditions immediately above each screenshot, original aspect ratio preserved, readable desktop and mobile page.
The renderer embeds exact asset bytes in one offline HTML file, uses no network or external scripts,
escapes metadata and derives counts from cases, not supplied percentages. Retain the manifest and
capture scripts for reproducibility; sharing the HTML shares all embedded evidence. Keep secrets and
real-user captures private; screenshot masking does not sanitize trace network payloads.
TEST: the report works offline and exposes findings, unreviewed captures and all gaps without manual app clicking.

DO hand back the local report link plus a compact Point · Verdict/gap · Next action table, one row per point with each column's status in it. State counts
for capture statuses and review statuses separately, disclose sampled coverage and missing video, and
name any reviewer decision. The offline report stays local unless Simon authorizes its destination;
the PR evidence follows § PR evidence template.
TEST: Simon can review every affected scenario from the report and its single comparison video without
driving the app himself.

## Handoff report beside design boards

DO build a handoff report (PDF, PR, client doc) from the final head: headed sections, one design-vs-build
pair per row at phone width, a one-line reason per deviation, rebuilt after each change batch.
DO capture from a seeded account in the boards' populated state (steps, calories, meals, macros,
program progress), never 0s or a fresh account. After a re-run seeder, check each day's totals, not
only write codes: a seeder that dedups by name can double-log days seeded under other names.
TEST: no capture shows an empty state the board does not, a removed feature, or a clipped component or
page bottom; check every page before hand-back.

## Phone evidence on every PR with a visible surface

DO post phone-width screenshots AND a phone-width recording (390x844 by default, with tap markers per §
Record it raw) for every PR with a visible surface, desktop too when the surface has one. Name the viewport
where it shows: in each image's alt (`..., phone`) and in each recording's heading (`### Checkout, phone`).
When no mobile surface exists, state it on one line in the PR instead: `No mobile surface: <why>` (e.g. a
desktop Chrome extension does not run in mobile Chrome). Simon, 2026-12-03, on a desktop-only PR: "Add mobile screenshots and fix the config so
that it doesn't miss mobile screenshots and recordings".
DO prove, unasked, on every PR that changes something a phone shows, that every control still works on small phones:
`python3 ~/.agents/bin/visual-check.py <page> --phones --against <the same page on main> --state ...`, one state per
changed screen and state, then post its last line (`Phones checked: ...`) in the PR. NUMBER: six sizes (320x568,
360x640, 375x667, 390x844, 402x874, 430x932) in WebKit and Chromium, normal text size only. Each link, button and field
takes a real trial tap; no text is cut, wrapped inside its tag or on top of other text; a control that main places
elsewhere fails unless the shift is named (`--moved "<name>=<why>"`). A picture, or "it is in the page", is no proof.
DO, for a screen only the project's own test can reach (signed in, a stand-in backend), run the same check inside that
test: `visual-check.py --phone-helper <file>.mjs` writes `checkPhone(page, {state})`, and its rows go back through
`visual-check.py rows.json --phones --against main-rows.json`. A text fault main has too is listed on the line, not failed; repair it
in the same PR when the PR touches that element. A control nobody can tap always fails.
DEFAULT: put the same check in the project's CI where it has Playwright; the hand run is for a project without it.
DO build the site for this check without asking: one build per head, under a lease with at most 2 workers, on a machine that loses at
most 10 percent of its processor time, with `local-capacity.py run --owner <session-id> -- <build command>`.
DO, for a native screen, tap every control in the smallest supported and a normal simulator with safe areas on, and post
`Phones checked: native 375x667, 402x874; <N> taps; 0 failing; moved: <none | name (why)>`.
DO compare taps that do nothing and people who get past each changed screen with the days before, after the deploy: the
PR's Smoke names that watch. (The fix for a headline that lay over a close
button at 320 wide while the pictures and Chromium were green).
DO show each phone image at a phone's display width: 300 px for one frame, 600 px for a before/after pair side
by side. `python3 ~/.agents/bin/pr-evidence.py size-images BODY.md` writes those widths from the alt (`phone`,
`before and after`) and adds the `<!-- pr-evidence -->` marker. Simon, 2026-12-03, on a PR
whose phone shots filled the page: "the mobile ones are too wide i think you're getting context drift and not
using the relevant skills".

## Baseline for a restore ask

Simon's words, 2026-12-08: "just compared to the original screenshot, not the prior change".

DO compare against the earliest approved image of the screen when Simon says "original", "as it was",
"as before" or "keep the design": the PR's first evidence screenshots, the approved mockup, or the
production capture from before the change. DON'T use the previous head, and DON'T use main once main
holds the change; both already carry what he wants undone. Each before/after caption names the baseline
file. `bin/draft_mode.py` adds this as a `BASELINE` line to the routing context and to a `Mode: draft`
brief. TEST: every restore before/after names an approved baseline file older than the change (the fix
for a restore compared to the prior change's screenshots twice, 2026-12-08).

## Two versions to compare: the whole before flow, then the whole after flow

**DO bring up both versions side by side in the test setup when he wants to feel a change, and walk him through the complete flow of the old one
first, then the same steps on the new one.** His words, 2026-12-21: "i want to see both states back to back [...] so that i can first see
the before flow and immediatelly the after flow". Same account state and same start screen for both. TEST: he starts the second flow
without waiting for a build, a deploy or a login.

## Hand-off check: every state of the artifact you hand over

DON'T count another file's render, one state, a DOM string or non-white pixels as the check.

DO run `python3 ~/.agents/bin/visual-check.py <artifact.html|URL> --out <dir>` on the exact file or URL
Simon will open, before any hand-off of a visual artifact (design board, mockup, dashboard, report,
HTML artifact, stitched image wrapped in an HTML page). Pass one `--state NAME=JS` per state he can
switch to, one `--viewport WxH` per size he will use (default 1440x900), one `--region CSS` per element
that must show content (a phone frame, a chart, a tile), one `--visible CSS` per element that must only be
whole (a title, a button), and one `--expect TEXT` per key string. Add one `--wait-for CSS` per element a
page that renders its data after load shows once ready (waits for visible after load and after each state's JS,
`--wait-timeout MS` default 30000; a timeout fails the row), and one `--route GLOB=FILE` to serve a local page a
fixture for its API route (content type from the extension, other requests pass through; a missing file exits 2).
DON'T hand-write a separate Playwright script for either, and DON'T run the pass through the built-in
browser pane: it can be hidden, which throttles CSS animations into mid-fade frames, and long screenshot
batches drop images (the fix for faded demo screenshots read as broken). Use the pane for interactive spot
checks only. The tool runs headless with reduced motion and loads the file fresh per row,
screenshots the full page, and exits 1 on any blank page or region, any region or visible element that is
not fully visible, missing string, page error or failed request (a media preload abort, an aborted fetch of a page it links to, or a request cut off when the tool closes the page is not one; a missing media file is). A full-page PNG Chromium returns painted only partway (one flat colour below some row) is re-captured in tiles automatically and noted in the row's result; a `warning:` note means the PNG covers only the top, so split the page before handing it over. A stitched image or PR image has no page: wrap it in a one-line HTML
page and check that, then view it.
DEFAULT: cap the table at 24 rows (viewports x states) and list every row; the default state is always row one.
NUMBER: blank means ink share below 0.05%, where ink is the share of pixels differing from the area's
most common colour; regions are inset 12% so rounded corners cannot pass for content. Not fully visible
means zero size, hidden, outside the document, cut by an ancestor with overflow hidden, clip, auto or
scroll (the fix for a Compare view that cropped every phone at half height while its strings were in the DOM),
or an element whose own overflow hides its content. Put the key elements of every view in `--region` or `--visible`.
DON'T accept "the string is in the DOM" or "the pixels are not white" as a pass; each proves one thing only.
DO pass, for every view that shows data, at least one `--expect` naming a seeded VALUE it must show (a
weight, a calorie total, a date in the seeded history), never only a label; a view showing zeros or an
empty list where the design or production-shape seed shows data fails, unless that row's state IS the
empty state. Seed per § Seed so every screen shows its success state first. TEST: every data row in the
pass table names its expected value (the fix for a mockup that passed "10 of 10" while every state was
empty, and handoff PDF captures that showed 0s against a populated design).
DO view the PNG of every distinct view type (default, each variant layout, each compare or detail view),
at least the default state. The tool proves content exists and is whole, not that it is right.
DO, on any failing row, fix the artifact and re-run the whole command, never only the failed row, and loop
until every row passes (the fix for a board that opened blank after one separate render passed).

DO view, before any message that hands Simon a preview link or says a UI change is ready to walk, a
screenshot of every new or changed screen and section at the phone width (402x750 default) captured from
THIS build, by opening the image itself (a capture alone is not a view). Fix anything broken (text or a
logo flush against a card edge, overlap, cut-off, wrong order) and re-capture. Name the viewed screenshot
paths in the hand-back, one or more per changed section. DON'T let a fidelity comparator, scroll heights,
unit tests, DOM strings or a walk log stand in for the look. TEST: every hand-back with a preview link
cites viewed screenshot paths from that build covering each changed section (the fix for a preview link
sent after metrics and tests only, whose new quote card ran text and logo flush into its edge).
DO, for a live URL, also run the interactive check in `references/browser-debugging.md` (hydrated, a primary
control responds, clean console, on the host Simon will use) after any worktree, server or config change; the pass table does not prove it.
DO hand over the printed pass table (also at `<dir>/pass-table.md`) and the `<dir>` path with the artifact.
DON'T verify a sibling file, a `setContent` copy or one state in place of the artifact he opens.
DO add, for a screen built from a supplied design source, the measurement report and difference
images from `references/workflow-loops.md` § Build from a supplied design source to the hand-off; this
pass table proves the page renders whole, not that it matches the design.
`design-board.py check <board.html> <dir>` is the preset for design boards;
`bin/mockup-shots.py` stays the per-state capture for mockup shells and does not replace this check.
A document a stakeholder reads also passes § Stakeholder document pass.
TEST: every artifact hand-off carries a pass table whose rows cover every switchable state of the file
actually opened, and re-running the command on that file exits 0 A PR evidence hand-off also lists, per video,
its scenario, its TLDR and the sampled first-UI, action and last frames, each matching that TLDR (§ Record
useful walkthroughs).

## Stakeholder document pass

Part of § Hand-off check for any report, PDF or deck a stakeholder reads. DO pass it before hand-off:
- No page or section repeats another.
- Page 1 states the outcome and names each feature by what it does, not by a label or ticket name.
- Every product claim matches the current build, read from code.
- Screenshots are whole screens, never cropped components, shot on a seeded lived-in account (rule:
  `skills/sk/skills/ship-mockup-before-after/SKILL.md` § realistic data; not restated here).
- Final state only: no "corrected" or "previously" notes.
TEST: the pass table has these rows PASS for the file actually opened (the fix for a handoff PDF rebuilt
about nine times over three days for repeats, a vague cover, empty-data and cropped shots).

## Research basis

Comparison review research, checked 2026-12-04:

| Primary source and adoption signal | Applied practice |
|---|---|
| [Chromatic UI Review](https://www.chromatic.com/docs/review/), [Storybook-team product with named customer references](https://www.chromatic.com/) | Compare head with base side by side, highlight changes, keep a review checklist. |
| [Percy](https://www.browserstack.com/percy), owned by BrowserStack, whose page reports 50,000+ platform customers and 528M+ screenshots compared | Baselines and visual diffs are established review tools. These figures are vendor-reported, not an independent ranking. |
| [Playwright](https://github.com/microsoft/playwright), Microsoft-backed, about 102k stars when checked; [trace viewer](https://playwright.dev/docs/trace-viewer), [videos](https://playwright.dev/docs/videos) | Reuse capture, action timing and diagnostic traces; a trace is investigation evidence, not the optional merge-review video. |
| [Argos](https://argos-ci.com/), open-source platform with public case studies and a demo build | Deterministic captures and baseline diffs reduce noise. Its homepage provides no comparable total adoption figure; do not rank it above the other tools. |
| [GitHub attachments](https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/attaching-files) | Inline PR attachment, 10/100 MB video limits by repository plan; no documented duration limit on that page. Verify playback after upload. |
| [FFmpeg filters](https://www.ffmpeg.org/ffmpeg-filters.html#hstack) | Equal height/pixel format for hstack; equal width for vstack; normalize timestamps, dimensions and frame rate before concat. drawtext needs optional font libraries and careful escaping, so reuse the existing Pillow bands. |
| [W3C media accessibility](https://www.w3.org/WAI/media/av/planning/) | Plan readable captions and a descriptive written alternative; avoid a mandatory audio/video-only decision. |

The majority terminology in Chromatic, Percy and Argos is visual testing/review (3/3), with baseline
comparison. None of these sources establishes a single concatenated comparison video as a universal
PR convention: that is the user's chosen presentation. Reuse the existing FFmpeg/Pillow engine rather
than adding a paid visual-review service; Chromatic/Percy remain useful mainstream snapshot-review
alternatives, but would add a service without producing the requested single video by themselves.
The useful additions are the timestamp index plus embedded chapters, per-step captions, optional
outline diff boxes on static pairs, an explicit size/duration budget and written accessible verdicts.
Speeding up waits helps brevity only when it does not conceal app latency or destroy alignment.


DO verify installed capabilities rather than pinning instructions to a release. Sources checked
2026-10-15: [Playwright snapshots](https://playwright.dev/docs/test-snapshots),
[emulation](https://playwright.dev/docs/emulation), [videos](https://playwright.dev/docs/videos),
[screencast](https://playwright.dev/docs/api/class-screencast) (rechecked 2026-11-06: `start` takes
`path`, `size`, `quality`, `onFrame`, and `fps` from 1.64; `stop` saves the file),
[release notes](https://playwright.dev/docs/release-notes) (1.59 adds `page.screencast` with
`showActions`, `showChapter` and `showOverlay`; 1.64 adds `fps` and the `style` option for action
decorations),
[agents](https://playwright.dev/docs/test-agents), [traces](https://playwright.dev/docs/trace-viewer),
[responsive design](https://web.dev/articles/responsive-web-design-basics),
[reflow](https://www.w3.org/WAI/WCAG21/Understanding/reflow),
[reference tests](https://web-platform-tests.org/writing-tests/reftests.html), and
[NIST interaction testing](https://csrc.nist.gov/projects/automated-combinatorial-testing-for-software/combinatorial-methods-in-testing/interactions-involved-in-software-failures).
Use [WCAG-EM](https://www.w3.org/TR/WCAG-EM/) as methodological support for scope, states and complete
processes; this screenshot workflow does not establish accessibility conformance.

## Seed the backend, hand me the frontend

When a change adds new UI, seed only the backend
prerequisites the UI can't create, then walk me through entering the data through the new screens
myself, step by step — that is where I catch the journey defects a green suite cannot. Never
seed past a new input and report the feature verified; a state written behind the UI proves the write
path, not that anyone could have got there.
