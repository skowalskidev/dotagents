# Pace a human through a manual multi-step flow

Reference catalog entry — load on demand. Used by `/sk:test-copilot` and `/sk:work-hyperspeed`.

When you drive a human through a manual sequence they can't see the internals of — a UI journey, a
paste-and-relay across sessions, a multi-step setup — the failure is dumping the whole plan and losing
them. Pace it. This builds on `rules/communication.md`'s five rules (always-on); these are the additions
pacing needs on top.

**DO keep the plan in a FILE and feed chat ONE action at a time.** The file holds progress and
observations (durable per `rules/process.md` — a ticket or `.context/`, never `/tmp`); chat never gets
the whole plan pasted again.

**DO show a one-line overview ONCE, then one action per message.** "12 steps, ~10 min" / "3 parts to
paste, then relay back". Unfamiliar effortful instructions overload at about FOUR chunks, so one action
per step is the ceiling.

**DO open every walk with its briefing, three short lines above step 1, and never ask for an action he already did in this walk**
(Simon, 2026-12-28: "always tell me, give me a briefing, which is TLDR of like, what? It is that I'm actually testing", and "What the fuck is the
purpose of me testing that shit again").
1. Write it in the scenario's row of the precondition table: `"briefing": {"new", "today", "then", "look", "judge"}`; `look` is one picture of
   today beside new. `scenario_preconditions.py begin-walk` refuses a row without it and prints the lines to paste:
   `**New:**`, `**Today → new:**` with the picture, `**You judge:**`.
2. A step that repeats an action with the same result (the same test card for the second offer) is yours: do it on the test account and send the
   result with the next new step. No repeat: the step sent again after it failed, another account or amount, another result. Must he do one again,
   as after a fix, draft it with `--again "<why>"`. The memory lasts until `end-walk`, three hours at most, also across scenarios.
TEST: `bin/scenario_preconditions.test.py` WalkBriefing: the draft check refuses both. Stop records the delivered step silently, so the next draft remembers it; no second reply is requested.

**DO format every step Do / Expect / Then with the real target**, and carry:
- one action per step — three things is three steps;
- a progress count in the header ("Step 4 of 12", "Part 2 of 3") so they never wonder how much is left;
- under ~40 words — more means the step is too big;
- what you are watching or waiting for, so they know your side is covered.
- the surface they act in, named by what they can see: a browser tab by its `▶` label and host, a
  window by its app name, a terminal by its directory. A browser walk follows `browser-debugging.md`
  § The test browser (one walk tab, closed when done; stale tabs swept before every step).

Never re-print an earlier or later step.

**DO show a change live as the old flow first, then the new flow directly after it, on the same device and from the same
account state.** TEST: the walk plan names both passes in that order, one device and one starting state.

**DO walk every step's path yourself first, on the same build, entry URL and account state the human
will use, and write down each screen between the step's start and its goal.** Then put every screen
they pass in the step, one line each: `On "<visible title>": tap <exact control>`; a question with no
right answer says so ("any answer is fine"). Close the step's actions with `Expect: <what the goal screen shows>`
so they know they arrived. Each line stays at most 12 words; past 5 screens, split the step. A setup
step (sign-in, seed, open the app) gets the same treatment. DON'T hand over a path you have not walked
on that state, and DON'T write a step that stops at an action ("tap Start searching") with no named
next screen. (the fix for a sign-in step that ended at "tap Start searching" and left Simon on an
unmentioned "Roughly how many points do you have?" question with no next move)
TEST: every step message carries an `Expect:` line naming a visible title or element, and every
screen Claude's own walk of that path passed appears in the step by its visible title.

**DO name every value a step asks him to enter:** the exact test account email for a sign-in or
sign-up (TestFlight and store builds included) and where its password lives (the project's
`CLAUDE.local.md` key name, never the value). A value he would type on a phone past 20 characters
(a URL, a code, a token-free link) goes as a QR code image or a short alias instead.
TEST: no sign-in or sign-up step lacks an account email, and no phone step asks him to type a string
over 20 characters (the fix for "give me test email to type in", "I don't know which email to use, I
downloaded new testflight" and "make a qr code im not typing that in").

**DO signal the hand-off as the FIRST action of any response that blocks on them.** They are not watching
the terminal. Fire the attention signal first, because parallel tool calls make later ordering
unreliable. This overrides answer-first ordering for a blocking step, and only there.

**DO record the finished step before you send the next one, and make that step the last thing you
say.** Append the step's result with `hooks/intent-ledger.sh note reconcile <scratch.md>` first. A
record written before the next draft lets it retain the step already done. Stop records delivered walk steps silently and never reopens a turn for a late note. (the fix for a 7-step walk where 6 steps were followed by "Step N is
recorded, waiting for you")

**DO end every step message with the hand-off line `Reply "done".`, and read the result yourself.**
On "done", capture the surface you can reach (the simulator per `ios-simulator.md`, the walk tab per
`browser-debugging.md`, the server log, the persisted state), judge it against the step's Expect line,
then send the next step or report the finding. A comment they volunteer is a finding.
**DON'T ask what they see, ask them to describe the screen, or ask for a screenshot of a surface you can
capture.** (the fix for a simulator walk whose every step ended "Reply 'done' or tell me what you see":
Simon pasted screenshots twice, then asked whether Claude could see it without them)
**DO capture a phone plugged into this Mac yourself, over the cable, at every step:** iPhone with
`xcrun devicectl device capture screenshot --device <udid> --destination <png>` (Xcode 27; check
`xcrun devicectl device capture --help` on an older one), Android with `adb exec-out screencap -p > <png>`.
View the image, then read the stored record or server log the step should have changed, before you judge
the Expect line. Say at the first step that you capture over the cable. (the fix for a walk on a wired
iPhone whose first 3 steps rested on "done" alone, until Simon asked for screenshots and log checks)
On a surface you cannot capture (a phone with no cable, another person's machine), keep `Reply "done".` and
name in that step the 1 capture the step's Expect line needs, e.g. "Reply "done" with a screenshot of
the receipt screen."; never a generic request.
TEST: each step on a wired phone names 1 screenshot file Claude took and 1 record or log it read; every
step message ends with `Reply "done".` or that line plus 1 named capture on an uncapturable
surface; zero step messages contain "what you see", "describe" or an unnamed screenshot request.

**DO take a needed picture of Simon's iPhone yourself outside a walk too; ask him only after your own try failed.**
`xcrun devicectl list devices` shows a phone you can reach as `available (paired)`; the capture command is the one
above. Limits:
- Only for a test or check he is doing with you at that moment. Look only: no tap, install, reboot or setting.
- Say in the same message that you took a picture of his phone.
- Keep it in the private scratch folder and delete it after use. Never commit it, and never put one that shows
  private content in a PR. No device id or phone name goes into a repository.
- Phone locked, away or not connected: ask him for the 1 named picture, and name what you tried.
(the fix for a check where he was asked for a screenshot that one command then took at once; he had to ask "can you not
screenshot from iphone youerself?", 2026-12-24)
TEST: each request to him for a picture of his iPhone names the capture that failed right before it.

**DO open every scenario of a test on Simon's phone yourself, iPhone and Android, set up to the part that counts; he
only looks and judges.** His words, 2026-12-24: "by default, control my phone and set up the test scenario so that I
don't have to, Do it myself and I can just preview the part that counts".
1. Prepare the state on the server (account, seed, switches) and pick the address that lands on the part itself: a deep
   link, an anchor, a query. For a clean sign-in state per round, serve the same page on a new `tailscale serve
   --https=<port>`: each port is its own origin, so no private tab is needed.
2. Name what is under test in the scenario's row of the precondition table: `"phone": {"server": "<test address>"}`,
   plus `"app": "<bundle id or package>"` for a native app. Then run `scenario_preconditions.py begin-walk`.
3. Before each step, once he is done with the one before, run it from the same folder:

```sh
python3 ~/.agents/bin/phone_preview.py open --session-id <session-id> --platform ios --device <id> --step <step> --expect "<words on the goal screen>" --look "<what he should look at>"
```

It opens the page or app, takes a picture, checks that the words are on screen and prints the one `Say:` line for him.
Exit 3 prints the one `Ask:` line to send him instead. Exit 4 means not proven: view the picture, fix it or name the
one tap that is left. It has no tap: a part no address reaches is that one named tap. View the picture yourself too,
read his request in the server log, then delete the picture.
Limits:
- Only for a test he is doing with you at that moment, and only the page or app under test.
- Never unlock the phone, buy, sign in to production, type a password or a real code, change a setting, or open his
  other apps.
- Phone locked or in use for something else: ask in one line. An iPhone does not tell which app is in front, so open the
  first scenario only after he said he is at the phone.
- When he asks to click through the walk himself, open the entry only and leave every click to him.
TEST: `bin/phone_preview.test.py` refuses another app, a production address and a phone with no running test, and asks
when the phone is locked; in a phone walk zero step messages ask him to open a page or an app.

**DO run the cleanup of test data as checked steps of the walk.** List every place the data reached (the
app, the server record, a connected app such as Apple Health), capture it there BEFORE anything is
deleted, delete it in one place, then capture what happened in each other place. Reopen the app while the
source entry still exists, to prove a deleted item does not come back. DON'T hand over a delete step for
data whose arrival nobody has checked. (the fix for test weights deleted before anyone had looked at them
in the connected app: "did you verify everything synced before i deleted?")
TEST: each cleanup step names a before capture, an after capture and the expected result in every place.

**DO wait for "done" before the next step, and DON'T advance past a failed one.** Collecting N
failures with one root cause means the later steps were never really tested.

**DO send steps, setup steps included, in the plan file's order, and name any skip or reorder in that
step's message with its reason** ("Skipping step 5: the seed already signed you in").
TEST: the sent step numbers rise by 1 each time, or the message names the gap (the fix for setup
steps sent out of order and steps skipped silently).

**DO keep every edit out of the tree the human's dev server serves while they walk.** Build a fix in a
separate worktree or hold it, and apply it only at a step boundary, after telling them the tab will
reload and which step to redo. DON'T let a delegated worker commit into the served worktree: the dev
server hot-reloads the open tab and drops the state they built up. (the fix for a fix that landed mid-step
and reset the human's in-progress form twice)

**DO treat the surface you handed over as theirs alone until they explicitly release it.** Release is
"done", "your turn", "you do it", "stop" or "I'm out", nothing weaker. DO answer a question, an
ambiguous or partial message or a status line in chat and touch nothing: no navigation, reload,
recording stop, served-code swap or dev-server restart. Read it only (screenshot, DOM, console,
network, logs). Announce any action you take there as its own numbered step first. DON'T read any
reply as release, and DON'T drive it while their step is open: two drivers in one live tab replay
each other's actions. (the fix for a walk where "look let me pass" was read as quitting: Claude
stopped the recording, swapped the preview commit and reloaded the tab mid-step)
**DO drive only the step they name when they hand one back** ("do that for me", "you do it"): announce
it, run that one step, then hand the surface back with the next step. DON'T read it as a release of
the rest of the walk. TEST: each Claude action on their surface traces to a step they named.

**DO queue every code refresh until the walk ends or the human releases it.** The served tree includes
the preview's checked-out commit and its server process, for the whole walk.

TEST: at any moment the human has exactly ONE action in front of them, a count of where they are, and a
clear signal it is their turn — and the full plan is in the file, not the chat. A step message is the
turn's last message. No file in the served tree, checked-out preview commit or server process changes while a walk is
open, and no click, keystroke, reload or navigation from Claude lands on their surface until an
explicit release; a question from them gets a chat answer and zero surface actions.
