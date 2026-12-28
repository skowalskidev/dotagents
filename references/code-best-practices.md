# Code Best Practices

Reference catalog for engineering-quality standards: code quality (DRY/SRP, reuse-before-build), logging/observability/failure handling, UX/UI standards, and scope discipline. Loaded on demand by skills and CLAUDE.md.

## Pin versions in the repo

`rules/engineering-standards.md` § Versions owns the latest-stable default; this section holds the
pinning detail.

**Research before pinning:** training-data version numbers drift. Confirm the version exists, is stable
(not alpha/RC), and is compatible with the stack and deploy target before pinning.

**Encode the versions in the repo so they're reproducible:**
- **Node:** a `.nvmrc` pinning the exact version (e.g. `24.18.0`) for `nvm use`, plus `engines.node` as
  a floor (e.g. `>=22`). Keep local dev, `.nvmrc`, and any serverless pin (Firebase
  `functions/package.json` `engines.node`) consistent.
- **Toolchain quirks:** a newer tool can need a newer Node than the project's default (e.g. Vitest 4's
  rolldown needs Node ≥20.12 for `node:util`'s `styleText`) — pin up, document it, tell me to `nvm use`.
- **DO suggest a newer Node for the project at hand when it helps the project:** its version's support ends within half a year
  (the `NODE HINT:` line at session start names it once), or a tool or package it uses refuses its version. Read first that
  the host and the packages take the new version; give it as one line with what would break.
  Simon's words, 2026-12-26: "if we have a new node version on the [config], but the project we're working on is a lower version
  and it would make sense and improve compatibility to upgrade the underlying project, then make the [config] also suggest it."
  DON'T suggest it only because a newer one exists, and DON'T change a project's version before his yes.
- **DO keep a login shell's Node default on the line that most of his projects pin,** and give the newest release to the config's own tools through
  Homebrew and `/usr/local/bin`: a project without its own `nvm use` starts on the default. Move the default when those projects have moved.
  EXAMPLE: the default stays 24 while one project asks for `24.x` and another for `>=24.21.0 <25`; the config's tools run 26.
  Simon's words, 2026-12-26: "And yes, upgrade node as well."
  TEST: each suggestion names the support date or the tool that refuses, and the project is suggested once per version.
- Other ecosystems pin equivalently (`.python-version`/`pyproject`, `.tool-versions` for asdf/mise,
  `packageManager`).

When bumping to "latest", apply then **build + test to verify**, and watch peer-dependency ceilings
(e.g. `firebase-functions@7` peer-requires `firebase-admin <=13`) — pin back what the ecosystem doesn't
support yet and tell me which and why.

## Mainstream first: check before you build, add or run

Simon's words, 2026-12-17: "so using existing packages etc almost always wins and if a package cannot do a few things which
we don't even care about then we still default."

`rules/engineering-standards.md` § Choose mainstream sets the default. The adoption thresholds and
decision record below apply at selection time through `hooks/mainstream-first-guard.py`.

When proposing or picking a tool, library, service, or approach, **default to the option with the
widest adoption and clearest community consensus** — official or large-org backing, high adoption
(stars / downloads / market share), active maintenance, and abundant docs. **Avoid niche / low-star
projects unless I explicitly ask for one**; a clever tool with 23 GitHub stars is a maintenance and
security risk, not a recommendation.

- **Cite the adoption signal** when you recommend: who backs it, rough stars/downloads, that it's
  actively maintained — from primary sources (the project's own repo/docs), per `process.md`.
- **Name the mainstream alternative you rejected and why**, so I can judge the call.
- **DO build on the widest-adopted existing solution before our own code (a utility, a feature, a
  dependency, a heavy run), and fix a proven package's blocker before replacing it:**
  `references/code-best-practices.md` § Mainstream first. `hooks/mainstream-first-guard.py` asks.

**DEFAULT: before writing a new utility, adding a dependency or adopting a pattern, look in this order
and take the first that fits Simon’s requested outcome:** (1) an OS or runtime facility (`flock`, cgroups through `systemd-run -p
MemoryMax=`, launchd/systemd timers, `timeout`, git's own commands); (2) the service's official CLI
(`gh pr merge --auto`); (3) the most-adopted package that covers the job in whole or
in part, built on, with our code only for the missing part; (4) our own code.
Record one line: option, adoption signal from its own repo or registry (stars, weekly downloads,
official or OS backing, a release this year), primary link, verdict.
**NUMBER:** one search, at most 5 minutes. Adoption floor: official or OS backing, or about 1,000 stars,
or about 1M weekly (npm) / monthly (PyPI) downloads. Refuse below-floor or unmaintained selections; a named reason for a departure does not waive this floor.
**Where the receipt goes:** a new config script carries a `mainstream:` JSON comment; every new
capability is declared in the acceptance plan and gets the same receipt in its commit or PR body.
The existing guard owns `validate_capability`, shared by ship and landing gates. Record `capability`,
`option`, `selected`, `adoption` (kind, value and primary HTTPS source; registry downloads include
`npm-weekly` or `pypi-monthly`), and `maintenance` (specific release/activity event, its event date within 365 days, and its primary source).
An official or OS-backed option names the recognized facility, concrete maintainer and official product host; other options bind canonical repository/registry identity and same-owner maintenance. The independent research judges open those primary facts before landing. Actual diff-added dependencies each match a researched selection, including when a plan declares zero new capabilities. When `selected` differs, add `reason` and
`selected_evidence` meeting the same adoption and maintenance requirements. A URL alone is insufficient.
These are receipts of the mandatory primary-source research, not proof that the guard fetched a URL.
Declare every capability in `Capabilities: ["id"]` for config landings; the product acceptance plan
provides the product denominator. Missing inventories stay unknown in metrics; gates refuse new omissions.
**Stdlib-only config scripts:** `~/.agents` Python runs with no pip dependencies (`dotfiles/Brewfile`
is the dependency list), so a package that fits only through pip is cited, not imported: keep the stdlib
code and name the package whose semantics it copies. A Homebrew CLI that fits goes in the Brewfile.
**Read the tool's limits before relying on it:** its documented resource needs, rate limits and the
failure modes on its issue tracker; for a heavy run, `references/testing-strategy.md` § Resource preflight.
**Verify every consequential capability claim before rejecting a package, model, or service.**
Compare the requested behaviors in a short table. For each one, name the behavior, supported /
unsupported / unknown, the exact current owner documentation or changelog link, the dated finding,
and the practical effect. Search the current version again before a rejection. Missing search results
mean unknown. Run a free read-only probe when feasible and record what it tested. A protocol fixture
checks message shape. A native performance claim needs observed use. Record the reason when a probe
requires spend or unavailable access. Preserve existing spend and credential boundaries.

**Keep the mainstream option for minor or unrequested gaps.** Use its native integration or a thin
extension. A replacement needs the requested criterion, Simon’s source and short quote, the concrete
outcome it blocks, and evidence that an extension cannot repair it. A miss against acceptance by a
custom solution reopens the original rejection before further custom work. Recheck the previously
rejected option after the observed miss, record what changed and use it when it covers the outcome.

**Use the existing receipt for this decision.** Equal `option` and `selected` names describe reuse.
An explicit `decision.kind` is `reuse`, `extend`, `alternative`, `custom` or `unavailable`. A custom
implementation names its actual maintained foundation as `selected` and the mainstream product
considered as `option`. A negative finding belongs in the decision record. Free prose cannot stand
in for the evidence table. For a rejection:

- Set `decided_at`, `blocking` (the row ID), and `extension_limit` (why a thin integration falls short).
- In `capabilities`, record each `id`, `status`, `finding`, owner `source` and ISO `checked_at`.
  Use a page in the project’s own repository, registry or verified official documentation. Reopen
  sources on the decision day or preceding day. Record their published version or release where available.
- For `unsupported`, include `probe.kind` (`free`, `unavailable` or `metered`) and `probe.evidence`
  with the observed result or why a free test could not settle it. A blocking row needs
  `impact: "blocks-requested-outcome"`, `requirement`, `request_source`, `quote` and `consequence`.
  Keep sensitive original messages in their authorized store and quote only the relevant criterion.
- For a reconsidered decision add `underperformance` with the actual `outcome`, evidence `source`,
  and ISO `observed_at`. Check the current owner source again on or after that date.

**Keep the proven package when it blocks or falls short.** Work it out in this order:
1. **A build or dependency blocker** (a version clash, a missing platform or build-system release, a
   failing native step): resolve it. Bump the constraint it clashes with, pick the release that supports the
   platform, add an override, or take the fix upstream. Read the registry page and changelog first: the blocker
   is often our own pin.
2. **A missing feature:** keep the package for what it covers and add a thin extension for the gap (a
   platform channel, a wrapper, an upstream pull request), never a rewrite of the parts it already does.
3. **A research verdict that names a package binds the build:** build on it. Building around it instead is a
   decision for Simon, put with the blockers tried, the features lost and the code we would then own.
`hooks/mainstream-first-guard.py` notes a dropped dependency in a manifest or a remove command.
TEST: every package removed in a diff names its blocker and the resolutions tried, and no own code
replaces a feature the kept package already does (the fix for a health-data package swapped for a
hand-written native bridge over a version-pin clash a one-line bump would clear, reversed two weeks later).
TEST: each declared new capability has a valid maintained mainstream receipt; URL-only markers, missing capabilities and low-adoption or unmaintained selected alternatives fail the gate. The standing inventory of our own reimplementations is `references/mainstream-audit.md`.

### Reuse table: one row per component, model-native first

Simon's words, 2026-12-17: "Also fix the config to lean to use exising things like this realtime model".

A capability receipt covers the dependency; the hand-rolled logic hides one level down, in the
components built on top of it. **DO write a `## Reuse` table in the plan before any code, one row per
component the change implements**: a transport or session loop, turn-taking, interruption, retry, a
parser or extractor, routing, a validation or answer guard, a state machine. Look for each in this order
and take the first that covers it:
0. **A model-native feature, when the product drives a model.** Hand the model the judgement: function
   or tool calling for routing and actions, structured outputs for extraction (dates, amounts, picks), the
   model's own turn detection and interruption, its built-in retrieval. DON'T write a regex, keyword list
   or heuristic over what a person said or what the model answered.
1. **The service's official SDK** over its raw protocol (a vendor's agents or realtime SDK session over a
   hand-written WebSocket loop, its streaming helper over a hand-parsed event stream).
2. An OS or runtime facility, then the most-adopted library (§ Mainstream first above).
3. Our own code.

Format, copied into the PR body as `## Reuse` (`/sk:ship-pr`):

| Component | Upstream | Source | Verdict |
|---|---|---|---|
| Realtime session loop | Agents SDK `RealtimeSession` | owner doc https link | reuse |
| Talk-over cancel | model turn detection with interrupt-response | owner doc https link | replace |
| Partner rounding | nothing upstream does partner-specific rounding | closest owner doc checked | custom |

Verdict is `reuse`, `extend` (thin code over it for a gap), `replace` (delete our existing handling for
the upstream feature in this change) or `custom`. A `custom` row reads `nothing upstream does <X>` with
the closest owner doc checked; it is the exception, never the default. A config repair's table (a
`Reuse:` commit block) adds an Adoption column and the `reject` and `decide` verdicts:
`skills/sk/skills/agent-config-update` § Search for reuse first. When a change touches a
component whose own handling duplicates an upstream feature, its row is `replace`: remove ours.
**DO verify each row against the owner's current docs this run** (`references/research.md` § Claims
about third parties); a remembered capability is a guess.
Enforced by: `hooks/mainstream-first-guard.py` notes a new client protocol loop or language-parsing
regex at the edit; `bin/pr-landing-gate.py` refuses a Standard or Deep PR whose `## Reuse` table is
missing or invalid (`reuse_errors`, the one parser); `/sk:ship-review` raises hand-rolled logic over a
listed or findable upstream as a blocker and records each with `python3 ~/.agents/bin/kpi.py
reuse-finding --pr <url> --component <c> --upstream <u> --source <owner doc>`; `bin/kpi.py reuse` measures
both (KPIS.md Build on giants).
TEST: every Standard or Deep PR body holds a valid Reuse table, and its review finds zero components
hand-rolled over an upstream the table missed (the fix for a voice feature that hand-rolled a realtime
socket loop, its own talk-over cancel, an answer guard that cut correct replies, an owed-answer retry and
regex matching of spoken dates and amounts, each a bug in live use, over the vendor's agents SDK and the
model's own turn detection, interruption and function calling).

DO let it replace the whole part where it can, and leave to the model what the model can do.

## Code quality

Simon's words, 2026-12-08: "are all centralized, reused, DRY, and the SRP, and SSOT. So, refactor if you need to."

- Keep everything DRY and SRP. Reuse existing components, utilities, types, and infrastructure before writing anything new; refactor to extract reusable components when warranted.
- When consolidating several similar components into a shared base, extract ONLY their overlapping/shared behavior into the base; keep each component's unique features intact and lose no functionality in the refactor. DRY where it genuinely removes duplication — don't over-consolidate or force-merge components whose differences outweigh their overlap.
- Decide explicitly whether new types are needed or existing ones should be reused; introduce new ones only when the feature warrants it.
- When logic stops being specific to one provider/service, refactor it to be generic with provider-specific code isolated — especially when adding a second provider of the same kind.
- Use the codebase's existing data-fetch mechanisms rather than inventing new ones (check what's used — search index, direct DB, etc.).
- For any UI work, enumerate every interface element (filters, buttons, controls) and verify each has a working backend handler.
- Before keeping a mechanism (e.g., polling), investigate whether a better one exists and verify online; if the current one turns out best, keep it — but check first.

### Mount a shared part the way its existing callers do

**DO read every existing call site before mounting a shared component, screen, hook or helper at a NEW
call site, and copy the mounting contract they share:** the wrappers, frames and providers around it,
the props passed alongside the ones you pass, the layout context it assumes (a full-height parent, a
scroll container, safe-area insets, a theme) and the events or callbacks they wire. Find them with
`git grep -n '<ComponentName\b'` plus its re-exports. NUMBER: read all of them; above 10, read every
caller passing the same props you pass, and count the rest.
**DO state any deliberate difference from the callers and why** in the PR's `## Regression check`
table (`references/testing-strategy.md` § Regression check), one row per newly mounted shared part
holding `mirrors <path>:<line>` and `difference: none`, or the difference and its reason.
**DON'T wire a shared part from its own props type alone:** its signature never shows the frame its
callers wrap it in, so the part renders, type-checks and passes its tests while laid out wrong.
TEST: for each shared part the diff newly mounts, the PR names the existing caller it mirrored, or the
stated difference and reason. (e.g. a sign-in screen mounted with a flag prop but without the
full-height frame every other caller with that prop supplies: its primary buttons floated mid-screen
instead of pinning to the bottom, and unit, type and e2e checks all passed.)

**DO build a new or replacement screen from the existing one, unprompted:** a new state of a flow (an
ended, refused or fallback screen), a variant at another price or plan, or a screen that replaces
another. Reuse the existing screen or component whose style fits, passing the new copy or price as
props; when none fits, compose the new one from the same shared parts (frame, header, card, buttons,
tokens) as the screen it replaces or sits beside. Prove the match with a `bin/design-diff.py` panel
of the new screen against its sibling at the same viewport, in one `## Regression check` row naming
the sibling.
**DON'T hand-build a one-off screen with its own layout and styles when a sibling exists.** TEST: every
new screen in the diff names the existing component it reuses or the sibling it was composed to match
(the fix for new ended-offer and regular-price paywalls Simon had to ask to restyle like the existing
paywalls).

### Shell commands

#### Agent-written shell fails fast and loud

`rules/process.md` § Agent-written shell points here. Applies to every script, compound command, trap
and background loop an agent writes.

**DO start every headless `claude -p` or `codex exec` child as a worker:** through the `claude`/`codex`
shell functions (the launchers), or with `AGENT_DELEGATED_WORKER=1` in the child's environment (a
command prefix, or `env={**os.environ, "AGENT_DELEGATED_WORKER": "1"}` in a script). An unmarked child
counts as one of Simon's sessions: ledger records, a plan, and an unlearned transcript the reaper keeps
forever. (The fix for 70 regression probes on
2026-11-28.)

**DO, in a multi-step command run through the agent's shell tool, chain every dependent step with `&&`,
or run the whole script inside `bash -c '<script>'` or a script file.** Open a script file or a
`bash -c` body with `set -euo pipefail`. Use `git -C <dir>` instead of `cd <dir>` for git.
**DON'T rely on `set -e` typed at the top of a tool command.** The harness evaluates the command inside
an `&&` list, where the shell disables errexit, so the next step runs after a failure (the fix for a
config sync where a rejected commit and a failed staged-list check ran on unnoticed).
TEST: a multi-step tool command with no `&&` chain and no `bash -c` or script-file wrapper relies on
`set -e` and broke the rule. Quick check: `set -euo pipefail; false; echo x` prints `x` in the tool.
**DON'T write a step and its success line as one `&&` list inside a `set -e` script** (`cmd > log
&& echo PASS`): errexit ignores a failing command anywhere but last in an `&&` or `||` list, so the
script continues past the failure and ends with every later line printed as if the run passed. Write
`cmd > log || { echo "FAIL step"; tail -20 log; exit 1; }` or an `if ! cmd; then … exit 1; fi`, so
the failing step itself is the last word (the fix for a real-stack script whose six failed steps
printed no PASS line, exited 0 and reported DONE).
TEST: in a `set -e` script, zero lines of the form `<step> && echo …`; every step's failure path
names the step and exits non-zero.
**DO write every variable in a delete path as `"${VAR:?}"`** (`rm -f "${S:?}"/*.log`, `rm -rf
"${DIR:?}/build"`): an unset or empty variable then aborts the command instead of expanding the
path to `/*.log` or `/build`. List the target before deleting it. TEST: zero `rm`, `rm -rf` or
`find … -delete` lines whose path holds a bare `$VAR` or `"$VAR"` (the fix for a scratch cleanup
declined for `rm -f $S/*.md` with an unguarded `$S`).
**DO delete temporary files as soon as their data is safe, by exact path, as a plain command of their own.**
Simon, 22 Dec 2026: "if the temporary files are no longer needed, then they should also be deleted". On another
machine the removal is its own `hc exec` call. DON'T put it inside `sh -c '…'` or behind a merge, test or copy
step: one part that needs approval stops the whole command, so an unattended worker waits and the files stay.
TEST: each removal of temporary files is a tool call that does nothing else (the fix for three stops in under
an hour by two workers).
**DON'T end a tool command inside a subdirectory** (`cd site/web && npx vitest …`): the harness keeps
that directory for the next command, so a later relative path resolves under it. Run a subproject tool
with `npm --prefix <dir> …` or inside a subshell `(cd <dir> && …)`, and start every multi-step command
from an absolute path (the fix for a base worktree created under `site/web/.context` and a results move
that silently did nothing, two commands after a test run that ended in `site/web`).
TEST: no tool command's last `cd` leaves the session in a subdirectory; every path in the next command
is absolute or anchored by its own leading `cd`.
**DO give every scratch file an agent writes in a shared scratch directory a unique name** (a commit
message, a state snapshot, a diff): `M=$(mktemp "$SCRATCH/commit-msg.XXXXXX")`, or a random or pid suffix.
The session scratchpad is shared by the session and every worker it starts, so a fixed name such as
`commit-msg.txt` lets one agent read, overwrite or commit another's file (the fix for a worker whose
commit went in under another agent's message).
TEST: no file an agent writes to a shared scratch directory has a name without a unique part.
**DO undo a temporary edit (a debug line, a mutation check) by copying the file aside before the edit
and copying it back, or by reversing that exact edit.** **DON'T run `git checkout [--] <path>` or `git
restore <path>` on a path holding uncommitted work:** it discards every uncommitted change in the path,
not only the temporary one (the fix for a checkout that dropped one debug line and three unsaved test
edits with it).
TEST: every checkout or restore of a path follows a passing `git diff --quiet HEAD -- <path>` or a copy
of that path taken this command.
**DON'T put `;` after a `cd` or after any step a later step depends on.** When the `cd` fails, the steps
after `;` run in whatever directory the shell was already in (the fix for a `git merge --ff-only` that
ran in another checkout and moved its local main after `cd <missing-dir> && …; git merge …`).
TEST: zero `;` after a `cd`, a lookup or a build in the command.
**DON'T test liveness with `kill -0` or split a pid list with an unquoted `$pids` in the agent's shell:** the
sandbox hides live pids from `kill -0`, and zsh does not word-split. Stop and verify processes per
`references/dev-server-hygiene.md` § Stopping from the agent's shell (`ps -p`, sandbox off, `${=pids}`).

**DO let a lookup, `cd`, cleanup or release step fail loudly.** Silence one (`>/dev/null 2>&1 || true`)
only when its failure is harmless, and say why in an inline comment.
**DON'T silence a release, unclaim or teardown inside a trap.** A swallowed failure leaves the claim
held for another session to chase (the fix for a trap whose silenced simulator `release-sim` failed
and kept the claim). Print the error and exit non-zero.
TEST: every `|| true` or `>/dev/null 2>&1` on a lookup, `cd`, cleanup or release step carries an
inline reason.

**DO check every value a loop depends on (a run id, a PR head sha, a path) non-empty before the loop
starts:** `[ -n "$RUN" ] || { echo "no run for $SHA" >&2; exit 1; }`. An empty or unknown value aborts
with what was looked up; it never reaches the poll.
TEST: no loop body uses a lookup result that was not checked non-empty first.

**DO run every wait expected to last over 60 seconds (CI, a deploy, a queued landing, a build, a
suite, a sleep-poll) as a background task and keep answering Simon while it runs;** react to its
completion notification instead of sleeping. A foreground wait blocks his messages until it ends.
Primary sources: Claude Code background tasks notify on completion
(https://code.claude.com/docs/en/sub-agents); GitHub asks for few
requests instead of polling (https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api), so a
wait on runs is one question for all of them (`references/git-pr-deploy.md` § After a push).
TEST: no foreground tool call waits over 60 seconds while Simon has written in the last 30 minutes
(the fix for a 9-minute foreground CI wait that left Simon unable to talk to the session).

**DO give every background wait or poll an exit condition, a timeout, and a non-zero exit printing the
last state it saw on timeout or on any state it does not recognise.** The completion notification then
carries the problem. Keep the loop's summed waits at least 5 minutes under the background tool's cap (2
hours for a `run_in_background` Bash task): the cap kills the loop with no verdict. Read the first
interim output within 2 minutes of launch and at every check-in.
**DON'T leave a background wait unread until it finishes.** (the fix for a CI wait that spun 30
minutes on usage errors from an empty run id.) Wait on PR CI with `bin/pr-ci-wait.py`
(`references/git-pr-deploy.md` § After a push).
TEST: every background wait states its condition and a timeout below the tool's cap, ends with its own
timeout verdict, and its first output was read within 2 minutes of launch.

**DO run a poll's status command once in the FOREGROUND and see it print a recognised state before
launching the background loop; the loop then runs that exact command, copied verbatim, extraction
included.** To wait on a web page, poll the data the page renders from (the JSON or API request in its
network log), never its HTML: a client-rendered page holds no content for `curl`, and a redirect
without `-L` returns none either. Inside the loop, exit non-zero with the command's error when the status
command fails or prints nothing: `s=$(<status cmd>) && [ -n "$s" ] || { echo "status failed: $s" >&2;
exit 1; }`.
**DON'T read a failing or empty status command as "still waiting".** An unsupported CLI field, a typo'd
flag or a missing id makes every iteration fail the same way, and the loop sleeps to its cap. (the fix
for a merge wait that read an unsupported CLI field and polled empty output to its cap, and for a listing wait whose loop grepped HTML its probe never read.)
TEST: every background poll was preceded by one foreground run of its status command that printed a
recognised state, and its loop body exits non-zero when that command fails.

**DON'T let a "nothing pending" exit pass on an empty set.** A wait for CI checks, jobs or files first
requires the expected items to exist for the right head or id (e.g. the check count for the head sha is
above zero), then waits for none pending.
TEST: a wait loop whose done-condition is "no pending items" also checks the item count. (the fix for
CI watches that reported done before the PR's checks had registered.)

**DO send a background command's full raw output to a log file and filter only when reading it.** A
watcher on a queued heavy job also fires on the wrapper's first waiting line and on no new output
for 5 minutes, not only on terminal states. When a job Simon is waiting on is queued, tell him at the
first check what it is queued behind and what clears it, before he asks.
**DON'T filter a wrapper's waiting or queued lines out of the command itself** (`| grep -v`).
TEST: no background command contains a `grep -v` of its own status lines; a 0-byte output file at the
2-minute read counts as unknown state, so inspect the capacity status (`local-capacity.py status`)
instead of reading it as progress (the fix for a simulator launch that sat deferred 26 minutes behind
`grep -v "capacity waiting"` until Simon asked whether it was stuck).

**DO stop a watcher, poll, monitor or scheduled wake the moment its target finishes or its owner hands
back,** and stop each one you started before your own hand-back. A delegated worker stops its own
before returning. DON'T leave a timer that wakes an agent whose work is done: every wake is a full model
turn (the fix for stale watcher timers that kept waking finished PR agents and burned quota).
TEST: at hand-back, no background task, subagent or wake you started outlives the job it watched;
stop or collect every subagent before the final message.

**DO read a poll's state from a field when the command's exit code encodes a status.** Under `set -o
pipefail`, `gh pr checks` (8 while checks are pending), `grep -q` (1 on no match) and `diff` (1 when files
differ) turn "still running" into "done" inside a loop or `if` condition. Poll a JSON field instead, e.g.
`gh pr view <n> --json statusCheckRollup --jq '[.statusCheckRollup[] | select(if .__typename ==
"StatusContext" then .state == "PENDING" or .state == "EXPECTED" else .status != "COMPLETED" or
(.conclusion // "") == "" end)] | length'`, or guard the command with an inline reason: `(gh pr
checks <n> || true) | grep -q pending  # exit 8 means pending`. (the fix for a CI wait that reported done with 15 checks
still pending.)
**DON'T treat an all-complete rollup as a finished CI wait.** Right after a push the rollup lists only
the checks registered so far, so a fast side workflow can complete it while the required workflow is
still queued. `bin/pr-ci-wait.py --require <job>` holds the wait until that required job appears. (the fix
for a watcher that reported green on 3 checks while the deploy workflow had not started.)
TEST: no loop or `if` condition under pipefail pipes a status-coded command without a guard or a
field read.

**DO judge a CI rollup by the newest entry per check identity (workflow + name), and count an entry
with an empty status or conclusion as pending.** `latest_checks` in `bin/ci_checks.py` is the
reference behaviour; `bin/pr-ci-wait.py` imports it, so a PR CI wait needs no watcher of its own. **DON'T fail a wait on a CANCELLED entry with a newer run of the same check:** a
concurrency group cancels the old run when an edit to the PR starts a new one.
**DO exit with its own code (e.g. 3, printing `CONFLICTING`) when `gh pr view <n> --json mergeable`
reads `CONFLICTING`.** GitHub starts no `pull_request` workflow on a conflicting PR, so the wait never
ends on its own.
TEST: a CI or merge watcher dedupes by workflow + name before judging, reads an empty conclusion as
pending, and has a separate exit branch for `CONFLICTING` (the fix for a watcher that failed a PR on a
cancelled run whose rerun had passed).

**DO brace every variable that a colon follows: `"${src}:${dst}"`, never `"$src:refs/..."`.** zsh reads an
unbraced `$var:` plus a letter (`:r`, `:h`, `:t`, `:e`, `:a`, `:l`, `:u` and more) as a history modifier,
even inside double quotes, and rewrites the value with no error. This hits git refspecs, `host:port`,
`user:group` and `key:value` (the fix for `git push origin "$c:refs/..."`, which zsh expanded as
`${c:r}efs/...` and git rejected with `src refspec <sha>efs/... does not match any`).
TEST: no `$name:` without braces in the command.

**DON'T keep a command or a word list in a scalar variable, or split one with `set -- $var`.** zsh does
not word-split an unquoted `$var`: `L="lockf -k …"; $L xcodebuild` exits 127, `sed -i … $files`
receives the whole list as one path, `for p in $ids` runs once, and `for pair in "a b" "c d"; do set --
$pair` sets `$1` to the whole pair and `$2` to nothing. Write the command out or use a function; hold a
list in an array, expand it with `${=var}`, or pipe a NUL-separated producer into `xargs -0`. Run a loop
over multi-word items inside `bash -c '…'` (the fix for a rename loop whose `git mv` never ran).
TEST: no `$VAR` in command position, and no scalar holding several words is expanded as arguments, a
loop list or a `set --` list outside `bash -c`.

**DO give macOS `sed` one `-e` per alternative, or `-E` with a bare `|`:** `sed -i '' -e '/a/d' -e
'/b/d'`. BSD `sed` reads `\|` in a basic regex as a literal pipe, so `sed -i '' '/a\|b/d'` deletes
nothing and exits 0 (the fix for a manifest regen whose stale lines survived).
TEST: zero `\|` in a `sed` pattern meant as alternation.

**DO quote a glob-like flag value (`--include='*.ts'`) and give every glob that may match nothing the
`(N)` qualifier (`x*.md(N)`), or run it in `zsh -c 'setopt null_glob; …'` or `bash -c 'shopt -s
nullglob; …'`.** zsh's default NOMATCH aborts the whole command line on one empty glob, so no other
argument is acted on. **DON'T mix a bare possibly-empty glob into a command that also takes literal
paths;** qualify it or list literal paths only. (the fix for `rm -f /tmp/a.sh /tmp/x*.md`, which deleted nothing.)
TEST: no unquoted `*`, `?` or `[` in a flag value, and no bare glob without `(N)` or null_glob shares
a command with literal paths.

**DO apply `references/dev-server-hygiene.md` § Machine-wide capacity to a script that runs leased
steps:** it owns the exit-75 stop.


### Hooks and guards: facts in code, intent through the Haiku step

**DO keep a guard's FACTS in code and send every judgement on intent or language to the shared Haiku
step, `bin/haiku_judge.py`.** Facts: file paths, worktree and repo boundaries, git state, leases and
ports, the shell parse, a literal secret or account value, a tool name. Judgement: did Simon say go,
is this a merge or push order, is this prompt only a status question, can this exact command's output
carry a credential, is this kill pattern unique to this agent, does this command only mention another
boundary's literal. A regex never reads intent: it refused a multi-line "go", a typo'd "self imrpove"
learning request, and re-fired the reconciliation nag on a status question.
**DO keep the keyword scan as the PREFILTER that decides whether to ask, and as the fallback when no
verdict comes back; never as the final word once a verdict exists.** Each caller has one fallback:
- **Security guards fail CLOSED** (secret-echo, process-kill, work-resource): only a heuristic hit is
  sent (process command lines, a pattern kill's scope, a boundary literal inside a command), the
  model's `ok` clears it, and no verdict keeps the deny. A definite hit (`gh auth token`, `killall`,
  an MCP boundary, a prod-write gate, a model-API shell call) is never sent.
- **Workflow gates keep their keyword result** (learning go, merge and push words, the reconciliation
  nag): the verdict decides when one comes back; no verdict leaves the old rule's outcome, so a
  model failure never grants an approval the old rule refused.
**DO feed a words kind Simon's own typed text only:** ask records, `typed_messages()`; never assistant
text, a peer note or a tool result (`rules/self-healing-config.md` § Safeguard changes, item 3).
**DO add a new judgement as a kind in `KINDS` with its question, plus stub cases in
`bin/haiku_judge.test.py` for the verdict, the refusal and the no-verdict path;** never a second
model call or prompt copy in a hook. Existing keyword suites set `CLAUDE_HAIKU_JUDGE=off` because they
pin the fallback.
How it runs: `claude -p --safe-mode --model haiku --effort low --tools ""` on the existing subscription
login (safe mode loads no hooks, so it cannot recurse; `--bare` needs an API key), 8 s timeout, cached
per input hash for 30 days, every verdict logged to `logs/haiku-judge.jsonl` (`haiku_judge.py log`).
Measured 2026-11-27: about 1.7-2.2 s per fresh verdict, 0.1 s cached. A hook that calls it carries a
settings timeout of at least 15 s.
Why not native `"type": "prompt"` hooks (https://code.claude.com/docs/en/hooks#prompt-based-hooks):
a prompt hook runs on every event with no prefilter, cannot clear another hook's deny (hooks run in
parallel and any deny wins), cannot choose fail-closed per guard, and `SessionStart`/`SessionEnd`
support none.
TEST: no hook's final allow or deny on intent or language comes from a regex while a verdict exists;
every words kind's input traces to typed text; `bin/haiku_judge.test.py` passes offline.

### Claims from complete reads

**DO rest every absence or timing claim on reads that succeeded over its whole scope: in a data
collector an agent writes, and in every statement Claude sends or submits (dispute evidence, a reply to
a customer or teammate, a PR claim).** Record each read's status; a failed, refused or partial read
(HTTP error, permission denied, truncated page, capped pagination, an inbox no connector reaches, a
second-hand summary) is UNKNOWN, never empty. Name the channels a claim covers ("in the app, by text
or on a support call"), or drop the claim. Compare a timing claim's two messages by their own timestamps.
**DON'T** default a failed read to `[]` or `0`, and **DON'T** write "never asked", "the only
cancellation" or "replied that day" past an unread channel.
TEST: the output names every failed or partial read, and each absence or timing claim lists its
channels and rests on no UNKNOWN read (the fix for dispute evidence filed as "never asked us for a
refund" while the support inbox was unread, and "we replied that day" about a reply sent before the
request; a gatherer whose failed reads became empty lists had nearly done the same).
**DO give every count, estimate, repo fact and "because" you state its read from this turn** (the
command, file or page), **or prefix it `guess:`**; an estimate names what it was measured from.
**DO open a reviewer's or source's cited clause at the owner's page before repeating it.** (The fix
for nine claims across six days stated from memory: counts, "already on dev", an invented reason
and a store-review clause quoted wrong in three PR bodies.)
**DO treat a merge or deploy-readiness claim as a timing claim:** re-read its PR state on the same turn,
per `references/git-pr-deploy.md` § Merging to the default branch.
**DO name the unit a platform or vendor report counts (device models, installs, active users, sessions),
read from that report's own definition, before quoting its number to anyone, and quote the people
affected only from a people metric.** TEST: every count in a sent statement names its unit and source
metric (the fix for a store's "no longer supports N devices" catalog-model count drafted to a teammate
as N users losing the app, while the install statistics showed none).

### Naming — the reader must not have to open the implementation

Applies to anything someone else reads to decide what a thing does: variables, functions, files,
skills, rules, config keys, commit scopes.

**Make the name reveal the intent.** It should say why the thing exists and what it does, so nobody
opens it to find out (Martin, *Clean Code* ch.2). `eyeball` and `d` fail this. `test-eyeball` and
`elapsedTimeInDays` pass. Avoid names that mislead: don't call something a `List` unless it is one.

**Scale the length to the scope.** The greater the distance between where a name is declared and
where it is used, the longer it should be (Pike, *Notes on Programming in C*; the same rule in Uncle
Bob's "the length of a variable name should be proportional to its scope"). A loop index is `i`
because its meaning is one line away. A globally-visible thing has no surrounding context at all, so
it earns a long evocative name.

**Both halves matter.** The second is the limit on the first: a shared helper used in rich local
context should stay generic, and a reusable utility named after its first caller is a worse name,
not a better one. Length is the consequence of clarity, never the target. If a shorter name is
equally unambiguous to someone who has not read the code, it wins.

**Worked example, `~/.agents` itself:** skills are `<group>-<what-it-does>` because they appear in a
flat global menu. The group list is data in `contracts/skill_naming.py` and the config suite fails on
a skill that matches no group.

**DO title anything the public sees (a gallery card, a store listing, a README or recipe H1) with the
product's name alone;** an internal file, layout, config or account name stays out of it, in brackets
too. TEST: the public title holds no identifier that only appears in the repo's file names or config.
(the fix for a theme's gallery card that read "Name (internal-layout-name)" because its recipe H1 did.)

#### Use the industry's name

`rules/communication.md` owns telling Simon the standard term; `rules/engineering-standards.md` owns
naming new artifacts with it. This is the method both point at.

**DO apply this to every named concept:** config parts, agent roles, modules, types and interfaces, database
tables and columns, API routes, events, and words on screens. Give one name one responsibility: a part whose
honest name needs "and" is two parts ([Google AIP-190](https://google.aip.dev/190): the same name for the same
concept, different names for different ones).
**DO name a local variable or private helper by the language's style guide, with no online search** (for
TypeScript, [Google's guide](https://google.github.io/styleguide/tsguide.html): clear to a new reader).
**DO read the glossary first.** A listed concept takes its term with no new search or tally; look an unlisted
one up once and record term and source there. The config's glossary is `contracts/glossary.json`; a product
repository keeps its own where it keeps its terms (one shared language per codebase:
[Ubiquitous Language](https://martinfowler.com/bliki/UbiquitousLanguage.html)). Keep a product's terms out of
the config's glossary: this repository is public.
**DO use the term of art in code and config, in its established meaning**
([Swift API guidelines](https://www.swift.org/documentation/api-design-guidelines/) § Use Terminology Well).
**DON'T put it on a screen:** screens take the words users know, never the engineering term
([NN/g](https://www.nngroup.com/articles/match-system-real-world/),
[Apple HIG Writing](https://developer.apple.com/design/human-interface-guidelines/writing)).
**DO keep a product repository's existing term unless it misleads,** and rename nothing there in passing.
**DO check each new name where it appears:** `bin/config-land-check.py` refuses a landing that adds a `bin/`,
`hooks/`, skill, reference or agent role name no glossary row covers; `/sk:ship-review` checks the new names
in product code.

**DO research the term online before the first name exists,** never from memory. Read how at least
4 major vendors in the category name it on their own product or docs pages, plus a vendor-neutral
reference where one exists (a standards body, a foundation glossary, the field's canonical book).
Count the vendors using each term and take the majority term.
**DON'T take one vendor's product brand as the category term, and DON'T coin a name when the field
already has one.**
**DO record in the living plan before creating anything:** Simon's term, the chosen term, the tally
with one link per vendor page, and the date. On a split, say so and name the holdout, e.g. "three of
four call it X, one calls it Y". If research is impossible (no web access, no vendor names it), record
the name as unverified and say so in the first reply. With no shared term, name by the intent rule
above.
**DO apply the term to every name the work creates:** folders, modules, skills, workflows, branches,
env vars and keys, ticket titles, and the external registrations (chat channels, source-host apps,
webhooks, cloud resources). Check the external ones first; each rename there is a manual step outside
the repo.
**DO keep Simon's term once he says so,** and record that choice so the next run does not raise it again.
WHY: a rename after the fact touches the code plus every external app and channel registered under the
old name. (the fix for an incident-triage agent that watches production and opens fix PRs, built and
registered everywhere as a "devops bot"; the tally, run only once Simon asked whether the name was
right, read three of four for "SRE": Microsoft, PagerDuty and Datadog say SRE agent, AWS says DevOps
agent.)
TEST: the plan holds the naming tally with links before the first artifact name appears in a diff; a
hand-off whose new artifacts carry a loose term while a standard one exists fails, unless Simon kept it.

### One owner, one door, others see only the answer

Pattern: `bin/provider_hostinger.py`. To copy it for another part (a provider, a service, a store):
1. **Owner:** one module holds every figure, rule and link of the part, and the reason for each figure. It runs where the part lives.
2. **Door:** one function gives a small answer in plain fields (`share`, `no`, `until`, `text`), never the figures behind it.
3. **Choice:** the part's own record names its module (`provider: hostinger`), and one place loads it by that name. No caller has an `if` for it.
4. **Failure:** no answer, or a failed one, costs the caller nothing it had before; the caller decides what no answer means.
5. **Test:** one test greps that nobody else names the part's rules; the others ask the door and look at the answer only.

### Single source of truth — derive, don't duplicate (DRY / SRP)

Simon's words, 2026-12-17: "make sure it's dry and SSOT and SRP and centralize and refactor analogic that needs doing that".

**An archived record is live data with an archived flag, not a legacy schema** (the soft-archive rule in
`rules/engineering-standards.md`, read with its legacy policy of no dead code): the reading code keeps the
one current shape and filters on `archived`. No read-time fallbacks, no second shape.

Owned by **`~/.agents/rules/engineering-standards.md` § "Single source of truth"**, which is always-on
and so already loaded whenever you are reading this. Not restated here.

Worked example: `~/.zsh-work-codex.zsh` and the `~/.agents` repo are one live location each,
symlinked/tracked so `git status` is the whole test. Apply the same discipline in code.

Detail moved from the always-on rule (each still binding):

- **Derive over store.** Don't persist state you can compute from an existing source. Store a
  value only when it genuinely must be recorded (can't be recomputed, or recomputing is too
  costly) — a stored copy is one more thing that drifts.
- **One source per fact.** A number shown in several surfaces (an SMS, a landing page, a call
  script) must all read the SAME source.
- **DO trace every reader of the old value before raising a limit, timeout or default,** and point each at
  the one owner. TEST: a search for the old number returns no second copy (the fix for a job limit raised to
  720 seconds while its caller still stopped at a hard-coded 600).
- **Single responsibility.** Each module/function/document owns one concern; put a piece of state
  where that concern lives, under a name that says what it is.
- **Share BEHAVIOUR, not just values.** A convenience — debounced autosave, optimistic update,
  retry, undo, a keyboard handler — is extracted to one shared owner the moment it appears a SECOND
  time. When extracting, port the most COMPLETE existing implementation's edge cases into that owner,
  never the newest copy's: a reimplementation silently drops the details that made the original
  correct, and nothing fails loudly.
- **A new guard belongs on every path that needs it, in the same change.** SSOT governs ADDITIONS,
  not just extractions: after adding a rule, check, constraint or validation to one path, grep for the
  sibling paths doing the same job and either fix them too or say why they're exempt — better still,
  put it in the shared owner both paths already read. A guard living on one path only is a defect the
  other paths keep reproducing.
- **Read the current setting.** When a setting changes, in-flight and derived behavior must read
  the UPDATED value, not a snapshot taken earlier — and account for race conditions when the
  setting can change while work is running.
- **DO apply a rule many current and future consumers need (test traffic, permissions, prices,
  eligibility) at one shared boundary the moment a second consumer needs it:** a view, default scope,
  middleware, write-time trigger or base class, fed at the source event, plus a drift-guard test.
  TEST: a new consumer gets the rule with zero code of its own; "remember to filter" is never it.

Examples moved here from the rule (each still binding):
- Derive over store: "is this the last retry attempt?" is inferred from the configured retry count
  vs. the current attempt, not saved as its own flag.
- One source per fact: a discount percentage set once and pulled everywhere, not typed into each
  surface. If two independent paths exist (e.g. two billing providers), each derives from its own
  single source; neither hand-maintains a copy of the other.
- Share behaviour: when asked to share one convenience, check the same surfaces for the others they
  each half-implement; they cluster.
- Share behaviour: an autosave copied without its flush-on-unmount quietly loses whatever was typed in
  the last debounce window.
- A new guard on every path: a content rule added to one generation path while a second path feeding
  the same output carries none.
- Lock in one variant: a persisted dev-panel A/B for a mobile wordmark shipped live and flickered on SSR
  hydration.
- Soft archive, why: we keep the record of what users created and then chose to remove, for analytics,
  recovery and understanding behaviour. A hard delete throws that signal away and is unrecoverable;
  retaining it invisibly costs almost nothing.
- Reuse an existing asset: before generating or retaking an image, fixture or build output, search the
  repo for it and the script that makes it; reuse, move or rename that one. TEST: no second copy of an
  asset the repo already produces (the fix for retaking a screenshot the repo held with its repro script).

That is not tidiness for its own sake. Rule copies lose information: `references/config-writing-standard.md` § Reference a config part; never re-explain it.

### Apply a shared rule at the boundary, never per consumer

Owns the detail of the rule's shared-boundary line. The codebase grows; a rule each consumer must
remember is a rule the next consumer forgets.

**DO put a classification or rule that many current AND future consumers apply in ONE owner that
the shared boundary applies automatically,** the moment a second consumer needs it. Governed kinds:
test or internal traffic, permissions, prices, feature eligibility, tenancy, soft-archived rows.
Pick the boundary every reader already passes through:
- data: a view or security-barrier view that readers query instead of the base table, a row-level
  security policy, or a default ORM scope;
- requests: middleware or a route wrapper;
- writes: a trigger or write-path function that stamps the classification once, at write time;
- code: a base class, a shared query builder or one exported reader function.
**DO capture new members at the source event** (sign-in, device registration, account creation,
config edit), writing the classification to the owner's table, so a new tester or a new SKU joins
the owner with no code change.
**DO ship a drift guard in the same change:** a contract or lint test that fails when a consumer
reads the governed data without the owner. Shapes: a test that lists every reader of the governed
table or column and fails on one outside the owner; revoked direct grants so only the view is
readable; a lint rule banning the raw call. Name the guard in the PR.
**DON'T re-apply the rule in each consumer** (a copied `WHERE` clause, a per-readout exclusion list,
a per-route permission check), and don't rely on review or memory to keep the copies aligned.
**DO check, when adding any new consumer, whether an owner already governs the data it reads,** and
read through that owner; a new consumer that bypasses an existing owner is a review finding.
TEST: a new consumer written with no knowledge of the rule still applies it, and the drift guard
fails when one reads around the owner. (the fix for a new analytics readout that counted internal
test devices because each readout carried its own exclusion copy and the new one missed a tester
group.)

## Background side work

Simon's words, 2026-12-16: "things should always happen in the background so that they never slow down any loading or block
any progression to any steps or anything."

`rules/engineering-standards.md` § Non-essential work runs in the background owns the default.

**DO use the existing runtime's background facility or shared task owner.** Fire-and-forget means the
user never waits for non-essential work, not an unowned promise: catch synchronous launch failures
and asynchronous rejections, including failures in the fallback or logger. Keep the UI thread and
response free of its CPU or I/O work; `async` alone does not move CPU work off the UI thread.
Start prefetch or sync ahead of the step once its inputs are ready; reuse its result through the
existing data owner. Apply § Logging's write-bearing prefetch check before moving a write earlier.
**DO degrade quietly on every side-work failure:** keep usable state or the existing fallback, log
through a failure-isolated path, and reuse the existing bounded retry owner when a retry is needed.
A telemetry exporter failing, for example, never disables Continue or replaces the screen with an error.
**DO keep required work required:** payment validation, access decisions and durable user writes
retain their correctness, idempotency and error handling under § Payment paths and § Build for
realistic use. A sync/read needed to decide the user's result is required work; background the rest.
Use the platform's existing lifecycle owner or durable job facility for work that must survive a
response or process exit; never rely on an abandoned promise for a required write.
TEST: compare base/head load and step timing under the same conditions, including a slow side task;
zero added waits, unchanged timing within the established measurement noise, and one injected
side-work failure leaves render, navigation and the next action working with no unhandled error.
Record the measurement and failure result in the change's verification evidence.

Sources: [Apple responsiveness](https://developer.apple.com/documentation/xcode/improving-app-responsiveness),
[Android threading](https://developer.android.com/topic/performance/threads),
[Next.js after](https://nextjs.org/docs/app/api-reference/functions/after),
[FastAPI background tasks](https://fastapi.tiangolo.com/tutorial/background-tasks/),
[OpenTelemetry error handling](https://opentelemetry.io/docs/specs/otel/error-handling/),
[Cloudflare lifecycle](https://developers.cloudflare.com/workers/runtime-apis/context/#waituntil).

## Logging, observability, failure handling

- Add verbose logging to everything at every step so final testing and debugging is easy.
- Log data shapes so correct types can be verified at every point in the flow.
- Handle version/compatibility requirements (e.g., minimum API version) at the connection-verification stage and tell the user exactly what's wrong; pin third-party API versions explicitly so payload shapes match SDK types.
- Ensure all errors land in centralized logging (cloud logs or equivalent) so production bugs are diagnosable without relying on a customer's recollection or reproduction attempts.
- Surface failures to the end user whenever an automated action fails and needs manual intervention — never fail silently.
- DO write five guarantees into the plan's acceptance criteria before building instrumentation
  (telemetry, analytics or log calls on a user path), each with its own test: zero added user-facing
  latency (fire-and-forget, never awaited on the path), never throws into or blocks its caller, fails
  without surfacing to the user while logging its own failure, never creates or changes app state, and
  stops entirely behind a kill switch. TEST: the plan lists all five and the matrix has a passing row
  for each (the fix for pay-path telemetry whose guarantees held only because the prompt named them).
- Implement every failure branch the plan/docs call out (declines, misses, retries) using existing infrastructure unless the plans say otherwise.
- DO give a decision that falls back on a timeout (which screen a user sees, which offer applies) a wait
  at least as long as the longest sibling wait on the same path, and cover a cold start: its fallback is
  a wrong answer, not a degraded one. TEST: each such timeout names its sibling wait and a production
  cold-start timing (the fix for a 1.5 s read that sent new invitees to the wrong first screen while a
  sibling read on the same path waited longer).
- DO read two things before starting a write-bearing request earlier than the step that used to send
  it (prefetch, register ahead, warm-up): how the server answers a repeat call (first write wins,
  upsert, refuse) and which of its inputs can still change after the new start point. When a repeat
  keeps the first value and an input can still change, fix the server to take the latest uncommitted
  (unpaid, unsubmitted) value first, or start the call where the inputs are final.
  TEST: the PR names the repeat-call behaviour of every request it moves earlier, with file:line (the
  fix for an early register whose first saved request was kept when the visitor changed their answer).

## Payment paths

Simon's words, 2026-12-16: "so will the [payment screen] retry gracefully anyway? then once it fails existing on live graceful retries
only then will it show the retry as a last result".

Owned by `rules/engineering-standards.md` § Payment paths let people pay and recover. The method:

- **Refusals.** Name the reason each refusal protects: double charge, wrong price, wrong payer, already
  holds. A check that protects money or identity blocks when it fails, as a passing failure the client
  retries (503); a check that only selects an offer, trial or discount fails open to the regular price
  and logs the miss. When the sellable terms differ from the shown ones, answer a re-quote code
  (e.g. `price_changed`) and make the quote read the SAME eligibility rule as the checkout, so the two
  cannot disagree. An already-subscribed buyer is routed to manage or upgrade, never sold twice.
- **Retries.** Retry network errors, 408, 429 and 5xx; never another 4xx. 3-4 attempts, waits about
  0.5/1/2 s with jitter, each attempt min(5 s, time left), an overall deadline near 10 s (NN/g's
  attention limit). Honour `Retry-After` when sent. Retry in the client only; the server answers a
  passing failure and never loops on the payment provider itself. A failed read is never cached as the
  answer.
- **Idempotency.** Each create carries a key derived from the whole request body (a digest) plus its
  scope, so a retry gets the first answer and a changed request gets a new object; clear earlier open
  sessions before creating, so one buyer never holds two payable sessions. A provider's "key in use"
  answer is a passing failure; a "same key, different parameters" refusal means the key was too coarse.
- **UX.** During a quiet retry the button keeps its spinner with an accessible label; after the
  deadline show one plain retry line, keep the chosen plan and offer on screen, and keep the same key on
  the next tap.
- **Prefetch.** Start the quote or checkout-session read when the paywall opens, in the background
  through the same retry owner; render the plan, price and buttons at once, never a page-level loader.
  A buyer sees a spinner only on the button, and only when the tap arrives before the read settles.
  TEST: a paywall opened on a slow or failing first read shows its priced, tappable buttons with no
  page loader, and a tap during the read shows the button spinner then opens checkout (the fix for a
  paywall that showed an error before the offer loaded, where Simon asked for load-behind-the-button).
- **One owner.** A shared client wrapper holds the schedule and the refusal-to-message table; a door
  with its own loop or message mapping is a defect to route through the owner.

Sources: [Stripe idempotent requests](https://docs.stripe.com/api/idempotent_requests),
[Stripe low-level errors](https://docs.stripe.com/error-low-level),
[stripe-node retry source](https://github.com/stripe/stripe-node/blob/master/src/RequestSender.ts),
[AWS backoff and jitter](https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/),
[AWS REL05-BP01](https://docs.aws.amazon.com/wellarchitected/latest/reliability-pillar/rel_mitigate_interaction_failure_graceful_degradation.html),
[Google SRE, cascading failures](https://sre.google/sre-book/addressing-cascading-failures/),
[Azure transient faults](https://learn.microsoft.com/en-us/azure/architecture/best-practices/transient-faults),
[NN/g response times](https://www.nngroup.com/articles/response-times-3-important-limits/),
[Stripe, limit subscriptions](https://docs.stripe.com/payments/checkout/limit-subscriptions.md).
e.g. a sign-up wallet whose two concurrent creates shared one coarse key answered 502 and lost every
buyer who hit it, while a quote that crashed with a 500 dropped a valid offer instead of being asked
again.

## Build for realistic use

Simon's words, 2026-12-24 on guards that refuse: "literally stall and cause more problems than than gain".

Owned by `rules/engineering-standards.md` § Build for realistic use, not theoretical cases; this is the how.

**DO default product behaviour to the freshest, simplest path a real user expects** (data syncs on
open, no minimum interval), then add a throttle, debounce,
minimum interval, cap or edge-case branch only when one of these names it:
1. usage evidence: production data, analytics or logs showing the pattern happens;
2. a reported bug or support case;
3. the platform owner's docs saying the call is rate-limited, prompts the user, or costs battery or
   quota at that frequency;
4. data loss, a security hole, a billed or metered cost the case would cause, or money lost on a path one normal buyer takes.
**DO write that reason beside the guard** (a code comment or the PR's Why column) and pick its number
from the same evidence (the documented rate limit, the measured pattern), not from caution.
**DON'T add a guard for a pattern no evidence shows** (a user reopening the app every few seconds, a
burst no client sends), and DON'T trade a visible delay against it: a guard that makes every real user
wait to protect against a rare case fails this rule.
**DO ask of each money case whether one normal buyer can reach it:** a double tap on one button, a reload, back, a slow
network, a retry by hand or by the app, the provider sending its event twice, a second device later. Those are built and tested, and
one tap never charges twice. A case that needs steps no buyer takes (two different offers tapped in two tabs within seconds) is not
built: read how often it happened in production, write one line with that count and the period into the PR's residual risks, and go on.
It holds no merge (`references/research.md` § Independent judges, the blocking bar). A count above 0 makes it a real case, and an unread one is
said as unread. Simon's words, 2026-12-28, on a lock for that two-tab case: "highly unrealistic and. It just introduces complexity into our system".
**This governs product behaviour only.** Security controls stay full, abuse on purpose included (`rules/engineering-standards.md`
§ Harden fully), and payment paths keep their refusals and retries (§ Payment paths); a guard that prevents
abuse, data loss or a double charge a normal buyer can meet always has its reason.
TEST: each new throttle, guard, limit or edge-case path in a diff names its evidence class (1-4) and
source, and one for money names the buyer's steps that reach it; a delay a real user sees traces to one of them (the fix for a 15-minute throttle on an app's
automatic data sync, shipped to dodge a rare OS permission prompt, so new data took up to 15 minutes to
show, then a proposed 1-minute guard against rapid reopening; Simon: no minimum guard, because restarting
all the time is not a realistic case).

## UX/UI

- Research current best UX/UI practices online for the feature, and include mobile design.
- Add loading skeletons wherever data loads into interface elements.
- DO give every part that arrives late its final size from the first frame, so nothing jumps or pops in. His words, 2026-12-22: "shouldn't have
  things popping in. They should already be in and have maybe loading skeletons if needed". TEST: a recording of the screen opening shows no
  element that moves after its first frame; on the web the layout shift (CLS) is at most 0.1 (https://web.dev/articles/cls).
- DO write what users read in a friendly, plain tone: what it means for them, then the next step. His words, 2026-12-23, on an update notice: "in
  a friendly manner but not cringe now it's very blunt and cold". `references/tldr-report-formats.md` § His voice has the same list of do's.
- Interactions must never freeze the interface: use optimistic updates; on navigation, show the next page immediately with a loading state instead of blocking until data arrives.
- Every item/state the feature surfaces to the user must be resolvable/actionable — no dead ends.
- **DO keep space for what is still loading: the content stands there at once, or a skeleton of its size does.** DON'T let
  anything pop in or shift the layout. TEST: a recording of the screen loading shows no element moving or appearing in space
  nothing held.
- **DO write product copy friendly, plain and informative, never blunt, cold or cringe** (`rules/copy-quality.md`). TEST: each changed text read alone is neither blunt, cold nor cringe.

### Disclose what the product does, and nothing it does not

**DO write a disclosure (store form, privacy label, consent text) from the code: one line per thing the product really does, with the file that does
it.** His words, 2026-12-22: "for the disclosures make sure were not over disclosing" and "if we don't do something don't false positive disclose".
DON'T leave out what the law or the store asks for. TEST: each line names its file, and each thing the code sends or stores has its line.

### Tell people their own facts

Simon's words, 2026-12-21, on a message that said only that there was a note about the cards: "why are you conservative? We
are talking about their cards and their interests." and, on whether it would work, "if they get a generic message like this?"

**DO name the thing itself in every message, notice and email to a person about their own account:** which card, which
amount, which rate, which date, and the next step.
**DON'T make a text vague out of caution** ("a note about your cards", "there's an update"), and DON'T write a rule, prompt
or PR text that tells an agent to. Hiding a person's own data from them protects nobody.
**DO keep out only what no message ever holds:** a full card number, a password, a code or a key, and other people's data.
WHY: a message without the fact is not acted on ([NN/g, error messages: generic messages lack context](https://www.nngroup.com/articles/error-message-guidelines/)).
EXAMPLE: "You have a note about your cards." becomes "Your [bank] card ending 1234 charges 24.9% on $1,200. Pay it by 3 March
to save $25."
TEST: read each changed user text alone: it says which item and which number. A text that fits every user the same = fail.

## Scope discipline

- Don't invent new things: if the existing system already provides a behavior, the new feature retains that behavior and scope — do not change present behavior unless explicitly asked.
- Note what already works in the codebase and build on it rather than rebuilding it.
- **DO run a formatter or auto-fixer only on the files the change itself modified** (e.g.
  `git diff --name-only <base>...HEAD`, filtered to the language, passed to the tool), in any language.
  **DON'T point it at a whole directory** (`dart format lib test`, `prettier .`): it reflows files the task never
  touched, they land in the feature commit, and a "restore formatting" commit plus extra review follows.
  TEST: a feature commit's diff holds no file whose only change is whitespace or reflow outside the task's scope
  (the fix for four whole-folder format runs, each needing a restore commit). The scoped
  form: `dart format $(git diff --name-only --diff-filter=AM <base> -- '*.dart')`.
  **DO run a formatter on a touched file only when that file is already formatter-clean on base**
  (the tool's `--check`, `--output=none --set-exit-if-changed` or `--lint` on the base blob passes); on a
  file that is not, keep your own lines formatted by hand (or the tool's range option where it has one:
  `prettier --range-start/--range-end`, `black --line-ranges`, `ruff format --range`; `dart format` has none)
  and say so in the hand-back. **DON'T apply `eslint --fix`, `ruff check --fix`, `dart fix --apply` or
  unused-import removal to findings that already exist on base**; fix only the ones your lines introduced.
  TEST: `git diff <base> -U0` holds no whitespace-only, reflow-only or import-only hunk outside the lines the
  task changed (the fix for a lint `--fix` pass over eight touched files, undone in two later commits).
  The hook stays scope-only: judging "clean on base" needs the project's tool version and config run on a
  base blob, which a hook cannot do reliably or cheaply.
- **DO make at most one small, reversible change for a defect in code outside your task that you cannot
  reproduce** (a screen on the tester's device), then write the finding up with its evidence and stop.
  A second unconfirmed attempt is a ticket, not a fix. DON'T iterate on the tester's device by guesswork:
  each unconfirmed change risks a regression in code you do not own. TEST: at most one change per such
  defect, and a finding naming the evidence (the fix for three layout tweaks to an unowned
  screen, two reverted, when the cause was the viewport height with the keyboard open).
- **DO carry a bug spotted along the way, outside the change's scope, to a verdict, never only a list
  line.** Record it as its own plan item, then run `/sk:work-does-this-make-sense-to-build` and
  `/sk:ship-verify-with-prod-data` to prove it is real (reproduced on main, counted in production read-only).
  On a BUILD verdict fix it on its own branch and PR off `origin/main` through
  `/sk:work-full-detailed-workflow` then `/sk:ship-full-detailed-workflow`, after the current task's
  deliverable; never fold it into the current PR. A delegated worker sends it to its orchestrator with the
  evidence instead. TEST: each `Outside this change:` item ends with a verdict and, on BUILD, a PR link
  (the fix for Simon re-stating "fix the bugs you spotted along the way, verified with prod" in two sessions).
