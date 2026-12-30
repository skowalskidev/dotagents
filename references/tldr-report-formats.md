# TLDR report formats — the block shapes a human reads to judge work

Person or unknown readers only, as `bin/agent_door.py reader()` decides. Agent, bot, job and file
messages have no length, shape or wording limits. Secrets and authority still apply everywhere.
Human exceptions live once beside the reader function, in `HUMAN_EXCEPTIONS`: typed-skill lists,
tables, requested full text, plans, prompts to paste and decision options remain whole, outside the
surrounding prose cap. Doubt passes. Excess length gets only a quiet note to the agent.

On-demand catalog. Sole owner of the SHAPE of the human-readable blocks that describe a piece of
work: what the user goes through, what the system does, what changed on this branch, and, when the change
is near money, what it does to a payment path, plus the shape of a message to someone else or one an
automation posts. Read it when writing a plan, a ticket, a PR body, an end report, or a message a
teammate will read.

**Boundary.** This file owns the SHAPE — which parts, in what order, and the test each block has to
pass. `rules/copy-quality.md` owns the WRITING: lead with the answer, the Five Ws completeness check,
the both-ways check for redundant clutter and missing information, no AI-sounding copy, no em dashes.
`rules/communication.md` owns where questions go and the shape of a message to a person (§ Answer
first). Don't restate either here.

Consumers: `/sk:ship-report-and-ensure-correct-user-system-journey` (every block), `/sk:ship-pr` (the before/after TLDR, user journey and system journey in the PR body),
`/sk:work-full-detailed-workflow` and `references/planning-and-tracking.md` (Block 1 AND Block 2 open every
plan, reflecting its current trajectory), `/sk:work-does-this-make-sense-to-build` (Part verdicts), the before/after producers listed in § Before/after unit. One owner, so a format fixed once is fixed everywhere.

## Human-facing messages

Simon's words, 2026-12-14 and 2026-12-11: "stop asking me to run things, you should do everything and all by yourself." and
"i don't know what you're asking me more context".

DO the request in full; when a rule stops one part, finish the rest and name that rule in one line. DON'T add a moral, a disclaimer, softer
wording or a second ask for what Simon approved (14 Dec 2026). A real risk or cost keeps its line; no security, payment, privacy or legal rule changes.

**DO name in the reply each part of his ask that you worked around, gave up or did less well than asked:** one line with what was asked, what
he gets instead, what stood in the way and what would remove it. A worker tells its parent, who tells him.
Simon's words, 2026-12-26: "there should be no silent failures. where you do, workarounds and then you give up on things because they are not
allowed and you just settle for inferior results". TEST: a reply after a workaround names it; a refused call with no line shows in
`bin/blocked_work.py report`.

The rule, number and TEST live in `rules/communication.md` § Answer first. This section holds its
example and the WHYs moved out of `rules/` to keep the always-on budget.

**DO write every step Simon must take and every fact he needs to act in full in the message that first
asks for it:** the exact terminal, URL, button label, file or reply words. **DON'T** write "from earlier", "above", "my earlier message", "my last
message" or "as before" instead of the needed content. **DO name the real thing:** the URL, button label, named terminal or file. **DON'T** write "the relevant page" or "the appropriate config".
Run `python3 ~/.agents/bin/outbound_message.py check-action <draft-file>` before sending an Action needed
reply. This checks the action block and its numbered steps without applying the outbound length cap
to Simon's reply. TEST: the Tailscale "command from earlier" example and shell commands in action blocks fail;
a named terminal input request or full login link passes. Quoted examples stay literal.

**DO write a decision ask in full once, in the end block only:** the question, each option with its
one-line meaning, the recommendation and the reply words. A row or bullet above it names the item and
stops. **DO make every later mention ONE line** (`rules/communication.md` § Answer first), such as "Still yours: uninstall Conductor? Until you
answer it stays installed. `yes` or `no`", until he asks about it or it changed; then write it in full again. Drop the mention when the turn adds nothing (§ Background-event turns). **DON'T** write a bare
"your a/b/c answer", "option 2", "the two decisions" or "see above". `bin/outbound_message.py check-action` checks a draft for undefined options and a first waiting ask with no full question. This writing rule has no Stop backstop. WHY: Simon was sent the same uninstall
question about five times on 22 Dec 2026 because this section asked for it in full each time.
TEST: "#2387 (Pip replay harness) is ready, waiting on your 'a/b/c' and spend answer." fails; the same
line followed by the question, `a)`/`b)`/`c)` lines, the recommendation and the spend question passes
(the fix for Simon's "what answer?" on 15 Dec 2026).

DO start agent-doable work within existing authorization immediately. Keep `Action needed` for steps
only Simon can perform; never park a follow-up queue, cleanup, verification or authorized learning behind
"say run X".

DO read the open-item query yourself and render pending steps directly, one line per item, grouped
by PR. Never ask Simon to run a listing, shell command or merge loop. Run agent-doable commands;
a human-only approval asks for reply words such as "reply merge 812", or the exact UI action.
**Never ask Simon to paste or type a command, including a `! <command>` line.** Run it yourself.
The one exception is a command only he can run:

**Do everything yourself; a command only he can run comes as one block ready to paste.**
Simon's words (24 Dec 2026): "both are true ie do all yourself but if it's a necessity for me to paste
them then give me ready to paste ones eg due to permission blocks etc but by default do everything youself"
**DO** run every command yourself, by every allowed route (`rules/connectors.md`).
**DO** give him one complete block when it can't be done without him (a permission block, a login, something
only he may run): the reason, where to paste it, the full command, what he should see.
**DON'T** hand him a command you could have run, or one he has to fill in.
EXAMPLE:

~~~
Action needed: start the worker once
Only you can run this: the permission check refused it for every agent.
Paste it in Herdr tab `worker-a setup`.

```sh
bash /tmp/start-worker.sh --name demo
```

You should see: `worker started`.
~~~

TEST: `check-action` passes this block and fails it without the reason, the place, what he should see, or
with a `<gap>` or a second command block (`hooks/outbound-message-guard.test.py`).
**DON'T put this chat's `!` in front of a command for a Terminal.** There it inverts the exit status, so the part after `&&` is skipped
([zsh, shell grammar](https://zsh.sourceforge.io/Doc/Release/Shell-Grammar.html)). TEST: 0 handed-over commands start with `!`.
Source: 2026-12-22, the second half of such a command never ran.

For human input, open a visible named Herdr space on the target machine in its trusted project folder. Open it with `focus: false` and name the space and tab in the ask: Herdr's sound and toast bring him there. Name an existing blocked agent's tab the same way.
For Claude fleet login follow `references/agent-hosts.md` § Fleet Claude login.
Observe that the terminal is waiting at the expected prompt before asking. The ask names only
that terminal and the input: "Type your Asus password in Herdr terminal asus-tailscale."
Never request the password in chat or put it in arguments, logs or a file; native approval rules
still apply. Open login URLs for him in the test browser and ask for the approval in that tab.
If a native takeover is required, invoke it before asking and wait for returned control.
Return to the terminal/browser after his input and finish the command's verification yourself.
A command explicitly requested as information may be shown outside an Action needed block;
it is never assigned to Simon. `check-action` rejects shell-command fences and inline shell commands inside
Action needed, the ready block above excepted. TEST: a long SSH ask fails; the named-terminal password ask passes.

DO copy this shape for a chat reply, Slack/DM, PR comment or message sent for Simon:

```
Action needed: approve the migration in [PR #812](https://github.com/org/repo/pull/812)
- Search results now cached 6 h, so a repeat search makes no API call
- Dates past the provider's 330-day horizon skip the call
- Migration 705 adds one nullable column; nothing else touches prod

Your call
1. Approve `db/705_add_cache_column.sql` in [PR #812](https://github.com/org/repo/pull/812)
```

WHY, one per rule:
- Line 1 action verdict (a status-only reply under `No action needed` while a click-through or merge word waited sat idle until he asked "are you stuck?"): Simon reads the first line and decides; the reader acts on line one or the
  reply failed. Nuance he did not ask for buries the line he needed.
- No prose paragraph: reams of prose are not thoroughness; they bury the one line the reader needed.
- One end question block (clarification, decision, confirmation, "want me to also…"): a question
  mid-answer stops him reading the answer.
- Subagent prompts follow the writing rules: a vague delegation returns vague work, and the subagent
  cannot ask a follow-up.
- A pasted example is not a spec: asking him to confirm its specifics spends the one-question-block
  channel on detail he never meant as a spec. He shows the SHAPE of what he wants; a number, name or
  step inside it is illustration, not a requirement.
- The caps hold per message, not per part: a reply answering three questions that gives each part its
  own bullets and step block reaches 9 bullets, which is how replies kept growing.
- An explicitly requested command carries its expected result; a copied line that also holds
  "Expect `other cmd`" passes those extra words as arguments (the fix for a secret-set command that
  failed with "received 5 args"). TEST: no requested command block holds prose or a second command.
- Close the session without invented checks: a time-only "the next X will confirm" item blocks
  archiving for nothing.
- The five writing rules live in `rules/communication.md`; `copilot-testing` and `parallelization.md`
  point there and do not restate them.

## Reply shape

The rule lives in `rules/communication.md` § Answer first: answer first, as short as lets him act. No program judges a reply.
Two layers carry it before Simon sees anything:
1. `output-styles/tldr.md`, the Claude Code output style (`outputStyle` in `settings.json`), sent with
   every request ([docs](https://code.claude.com/docs/en/output-styles)).
2. `bin/reply_shape.py context_for`, the last line of every prompt's context on Claude and Codex: `CONTEXT` on his
   prompt, `AGENT_CONTEXT` on a turn an agent's or job's message woke.

`references/planning-and-tracking.md` § Stop and the next input owns the sole human-answer backstop.
Question, promise, outcome and PR records are kept silently, without staging reply advice.
The existing writing rules above still govern the reply before it is sent.
DO state his part on a status-only message too, and again on his messages or a changed outcome (moved from
`rules/communication.md` § Answer first).
DO put his part first in a plan: his steps, never your own ("Your part later, about 15 minutes: ..."),
your steps in the plan file.
Covered: every main chat, and a worker's reply to a prompt Simon typed into it. A worker's brief, an
`<hc>` relay and a headless `claude -p` run report to an agent and pass. TEST: `reply_shape.py kinds` shows answers to him at a median of 60 words or fewer,
long text he asked for counted apart; `bin/noticed.py` records that daily as `long-answers`, and beside it the replies and words of the
turns he did not start in the chats he types in.

## Long and short

Two replies of the real shape, their content replaced. The short one keeps his part, what failed or may fail, and what he asked for. It
drops how it was found, what was checked and passed, and what goes on by itself. A table, a failure, a risk and a text he asked for are
never what gets cut.

He asked "why did the upload fail, and is it fixed?" The long one:

```
**The upload failed because of our size check, and I've fixed it.** Nothing needed from you.

- **How I found it:** I read the server log for today and yesterday, then sent the same file from a test account and got the same refusal.
- **The cause:** the check counts the file before the app shrinks it, so a photo from a newer phone is over 5 MB although the stored copy isn't.
- **The fix:** the check now runs after shrinking. I added a test for a large photo, and it passes, as do the other 40 upload tests.
- **Also looked at:** video uploads use another check and are fine.
- **Who it hit:** 12 uploads failed since Monday. Those people have to send their photo again.
- **What happens next:** the change is merged and live. I'll read the log again tomorrow morning.
```

The short one:

```
**Our size check refused large photos. Fixed and live.** Nothing needed from you.
12 uploads failed since Monday, and those people have to send them again.
```

Another agent reported while he was away. The long one:

```
**Nothing new needed from you.** I went through the list after the report came in.

- **Closed:** three leftover items for changes you already had merged (#101, #102, #103).
- **Still listed but done:** your phone test from last week. The program won't let me close it, so the config lead has that fault.
- **Old questions:** most of the ones it wants asked again are settled, so I won't ask them.
- **The clean-up** still waits until you're back.

Your list from earlier hasn't changed. The one with a deadline is `merge 104`, by noon tomorrow.
```

The short one is one line, for the fault that is new: `The to-do program can't close a finished item. The config lead has it.` The closed
items go in the plan, and `merge 104` was already asked. His next message gets `Your part: type merge 104 by noon tomorrow`, above the
answer to what he wrote.

## Priority line

Simon's words, 2026-12-24: "also remember that teh [feature] is no 1 priority above all else".

The pointer lives in `rules/communication.md` § Answer first. This section holds the rule, shape and
TEST. The priority classes are `references/parallelization.md` § Place tasks across machines.

**DO open every reply to Simon with one `Priority:` line per open high-priority item while any is
open (a turn he did not start takes none: § Background-event turns), above the `Action needed` line and before anything else, even when he is busy with a side task
and the reply answers that side task.** The line holds the item and its state only: the blocker and
who clears it, or the exact merge words. Keep the plan's high-priority rows as the priority ledger and
build each line from a fresh read of their workers and PRs, never from memory.

```
Priority: [#812 Back reopens checkout](https://github.com/org/repo/pull/812) ready: type `merge #812`
Priority: P0 [ABC-42](https://linear.app/org/issue/ABC-42) fix: review round 2 of 2, push due 21:30
Action needed: reply merge 812, then approve the sign-in prompt
- The sign-in screen requires confirmation on your device
```

- NUMBER: one line per high-priority item, at most 3 lines; more than 3 open goes to one line naming
  the count and the most urgent.
- A ready priority item also fills the `Action needed` line ahead of any side-task step.
- Drop the line the moment the item merges, closes or Simon lowers its priority.

TEST: while a high-priority row is open in the plan, line 1 of every reply to Simon (such a turn aside) starts with
`Priority:`; a priority worker's ready report reaches line 1 in the very next message (the fix for a
priority PR that sat merge-ready, its worker asking for `merge #N`, while replies led with a
low-priority credential walkthrough until Simon said the priorities were not being prioritised).

## Answer the prompt

Simon's words, 2026-12-08: "I also asked you a bunch of questions just now and they kind of disappeared, so can you just give
me the questions and answers summary here?"

The rule and TEST live in `rules/communication.md` § Answer first. This section holds the shape, the
pre-send check and the WHY.

DO answer, in the final message of every turn that answers a Simon prompt, each question and point
that prompt made, in his order, one bullet each, right after line 1 (and any § Priority line above it)
and before any status bullet:
- a question: `Yes: <why>` or `No: <why>`, or the direct answer;
- a claim he asked you to check ("correct me if I'm wrong", "is it", "should we"): `You're right: <why>`
  or `Correction: <what is true>`;
- a point he made with no question: one line saying what you did with it.

The same holds for the reply that delivers background work the prompt started, and for questions he
sent mid-run (text between tool calls is collapsed, so only the final message counts). Status, PR
heads and the end block follow the answers.
Repeat there every answer given earlier in the turn, a subagent result or an artifact (moved from
`rules/communication.md` § Answer first).

```
Action needed: type `merge #812` for [PR #812](https://github.com/org/repo/pull/812)
- No: a returning buyer never restarts the quiz; Back now reopens checkout
- You're right: anyone who reaches the paywall can pay; the extra gate is gone
- [PR #812](https://github.com/org/repo/pull/812) is green and its preview serves the new build

PR status
Needs your ok
- [#812 Back reopens checkout](https://github.com/org/repo/pull/812): returning buyers skip the quiz. Type `merge #812`
```

**DO hold every verdict, early read and plan until the research returns when Simon asks to research
or verify before answering** ("research this, then plan", "verify online first"). Until then, say in
one line that the research is running and its ETA, and keep its topic out of the end block.
TEST: zero replies before the research returns carry a verdict, recommendation or plan for that topic
(the fix for an "early read" and partial plan sent while the research he asked for was still running).

**DO give a check ask** ("ensure everything works", "see if X happened", "is it ok") **one clear yes or no with its evidence and, on a no,
the next step,** e.g. `**Yay, all good:** <evidence>` or `**Nay: <what is broken>.** <next step>`. Put an unchecked
scope inside the verdict ("Yay for web; iPhone not walked"), never as a hedge bullet that withholds it.
TEST: he can read off yes or no without asking again (the fix for a
post-merge check whose hand-back spread "yes for web", "not checked" and status over 4 bullets, so
Simon had to ask "all good or not, yay or nay").

**DON'T** end a long run on status alone, and DON'T re-answer an older prompt whose questions an
earlier message already answered.
Pre-send check: list every `?` and every "should we", "is it", "correct me" or "am I wrong" in the
triggering prompt and in each message he sent during the turn; each has its answer bullet above the
first status bullet. A missing one goes in before sending. TEST (moved from `rules/process.md`): the
last message answers every question asked during the turn.
WHY: across a long turn the work's status crowds out the question that started it; Simon then sees a
wall of status and has to ask again (the fix for a session whose closing messages reported PR status
and never answered "should we just let people on the paywall pay?").
The ledger retains the typed questions and delivered replies for accounting. Stop adds no reconciliation reminder after an answer.

## App build line

Simon's words, 2026-12-19: "will the fix not require a new build?"

The pointer lives in `rules/communication.md` § Answer first. This section holds the rule, shape and
TEST.

**DO state whether a new native app build is needed on every hand-back that names a PR or change for
Simon to merge or deploy, in a repo that ships a native app** (a top-level `ios/` or `android/`
directory, or a native shell that loads hosted web pages). Put it in the `Action needed` line or in
the numbered step that names the merge, one line per PR, as one of:
- `No app build needed: <why>`, e.g. every changed file is hosted web, so installed builds load it on
  the next page load;
- `Needs an app build: <which parts wait for it>`, naming what users get at deploy and what waits for
  the store release.

**DO derive it from the PR's changed files and its `Waits for the new build:` line**
(`references/git-pr-deploy.md` § Deploy safety check 4), and copy the PR's Deploy TLDR app build line
word for word.
**DON'T write one verdict for a set of PRs whose verdicts differ, and DON'T leave it for Simon to ask.**

```
Action needed (2): say merge for [PR #812](https://github.com/org/repo/pull/812), then retarget [PR #813](https://github.com/org/repo/pull/813) and say merge
- [PR #812](https://github.com/org/repo/pull/812) No app build needed: only hosted web files change; installed builds load them on next open
- [PR #813](https://github.com/org/repo/pull/813) Needs an app build: the new paywall header waits for 1.5.0; the price fix is live at deploy
```

TEST: every hand-back naming a mergeable PR in such a repo holds a `No app build needed` or `Needs an
app build` line per PR, matching that PR's Deploy TLDR (the fix for a merge ask on a web change to a
hosted app screen that never said whether its sibling PR's native part needed a build).

## Message for someone else

The rule lives in `rules/communication.md` § A message to someone else. This section holds the number, the shape,
the pre-send check and the override. It covers every message read by anyone but Simon: a Slack/DM or
email to a teammate, a PR or ticket comment, and a draft Simon sends as himself.

DO write it as:
1. Line 1: the ask, or the verdict when it answers their report, naming the real thing (PR number,
   screen, date).
2. At most 4 bullets (`- `) or numbered steps, ONE fact, link or step each, at most 20 words.
3. A figure the reader needs gets its own bullet. DON'T pack figures into parentheses or chain two
   facts with "and"/"so" on one line.

**DO read a sent message back where it was meant to stand (the thread or the channel) and give Simon that message's link.** His words, 2026-12-21:
"are you sure you messaged and replied under the correct threads i don't see replies". TEST: the link opens the thread he named.
**DO write a promised message as an open row the moment it is promised, with the event it waits for** (`bin/obligations.py`, "when: deployed", then
the send), so the event brings it up. His words, 2026-12-24: "Didn't I tell you to message [a teammate] about that? Did you drop this?"

### His voice

**DO write every message to a teammate, sent or drafted as Simon, in his voice: "friendly but not cringe and also informative".**
- Casual and plain, the way a friendly colleague types: contractions, "so", "if you want".
- Informative: what it is, why, the link, what happens next.
- Not cringe: no emoji, no exclamation mark, no "happy to", no "whatever's easier", no praise or pep.
- Not cold: DON'T send bare facts; say what they mean for the other person and leave them the choice.

After he rewords a draft, show the new text and wait for his yes. Replies to him, PR texts, bot posts and customer
texts keep their own rules.

| Draft | His verdict |
|---|---|
| Someone asked for [feature] on Android. I have an Android phone, so I can complete it or hand it over to you. | too cold |
| Hey! Someone asked for [feature] on Android :) I've got an Android phone, so I'm happy to finish it myself, or hand it over to you if you'd like to take it. Whatever's easier! | "that's cringe now" |

```
Hey, someone asked for [feature] on Android so I started a draft PR: [link]
- The plan is to do it like the iPhone one and reuse your page code
- I have an Android to test with so I can finish it, or you can take it over if you want
```

He approved the last one. TEST: `bin/outbound_message.py check` refuses the second and passes the last; a cold text passes it
too, so read the draft for its tone yourself.

**DO bind a relayed or bare send ask to Simon's own newest open ask first** (`bin/ask_binding.py bind`,
`references/parallelization.md` § Agent roles): the draft answers only the asks it prints and cites one.
**DO before drafting:** read the whole thread (every reply, file and image since the message you
answer), check the person you address is the one acting now, and state as done only what is done
(never "I'll …" for work an agent can finish first). Thread a reply to a go-ahead under the message that
gave it, and name that message in a relayed brief. Under a draft shown to Simon, add one
`Covers:` line naming each of their asks the draft answers, and any it leaves open.

**DO write a draft Simon sends as himself to a client or the client's team as delivered outcomes:**
list what now works, drawn from the whole delivered feature list (the plan's done rows, merged PRs),
not from this session's last fixes. DON'T list bugs found or fixed in his own work unless the reader
asked about one. TEST: every done feature row appears or is named left out on purpose, and no line
reports a defect in his delivery (the fix for "you missed some stuff i did like autofill", "omit the
bugs" and "no fixes mention just a clean handover").

**DO read a message back after the send, in the place he asked for it: in the thread or at top level.** TEST: the hand-back
names that place and links the message as read back.

**DON'T** open with a greeting run-up or context the reader already has, add the `Action needed`
line (that shape is for Simon), recap, or close with "let me know if you have questions". Offer
detail in one clause ("details on request") only when it exists.
NUMBER: at most 5 non-blank lines and 100 words, a one-line greeting, a short sign-off and a fenced
agent prompt excluded;
about 20 words a line. These are what reads well on a phone, a guide and no gate: no program refuses or shortens a message for its length
or its shape.
TEST: count each line's words and the facts per line before sending (the fix for a 99-word teammate
DM of 3 lines at 21 to 46 words, figures in parentheses, that passed the 100-word cap).

```
Hey, [PR #812](https://github.com/org/repo/pull/812) (search cache) is ready for your review.
- Adds one nullable column; nothing else touches prod
- Needs your yes before Monday's deploy
```

**DO add a paste-ready agent prompt when the ask needs multi-step work an AI agent could do for the
recipient** (Cowork, Claude, ChatGPT): ONE fenced code block in the same message, below the human
part. The prompt holds the goal, numbered steps, the exact names and values, and stop cases that name
actions (never pay, never enter a password or 2FA code, never delete anything). **DON'T move it to a
ticket or doc instead;** the recipient copies it straight into their agent.
NUMBER: the 5-line, 100-word and per-line caps count the human part only; `bin/outbound_message.py`
skips every line inside a fenced block. One block per message.
TEST: a DM asking for agent-doable setup carries the prompt inline in one fence and passes the check
with no override (the fix for a credential ask whose agent prompt was moved to a ticket).

````
Can you create a read-only API key for the reporting service? Prompt for your agent below.
- Send me the key name when done; the key itself goes in the vault
```
Goal: create a read-only API key named reporting-readonly in the Example dashboard.
1. Open Settings > API keys and choose Create key.
2. Name: reporting-readonly. Scope: read only. Expiry: none.
3. Save the key into the team vault entry "Reporting API".
Stop and ask me before: paying for anything, entering a password or 2FA code, deleting any key.
```
````

DO check each factual claim and each ask in a draft against the vendor page or the live account
before showing it, keep only what the task needs, and name the exact item (PR, URL, role, setting).
TEST: every claim in the draft names the page or account it was checked on (the fix for a client ask
listing a role the developer account already held).

DO show a draft for Simon as the message alone in one quote block, under a chat reply that itself
follows § Human-facing messages. Both stay TLDR: the draft at most 5 lines, the reply around it with
no commentary restating the draft.

DO open a reply to someone's report or question with the verdict on line 1 when no ask exists
(`rules/communication.md` § Answer first): "All ok, nothing was broken." or "You're right, it was
broken; fix is in PR X." Detail below it only where it changes their action; no investigation
narrative (the fix for a reply that opened with "Checked it, and the fallback worked for all 5.").

DO lead with the action when a reply to a teammate's proposal carries a decision: line 1 is what to do,
with its numbers; then the rule for what comes next; then the one-line why; the acknowledgement ("your
inputs check out") goes last. End on the suggestion, never a question, and name whose figure each is
("your table", "my query"), never a bare "ours". TEST: no line before the action thanks, agrees or
confirms (the fix for an ads-scoreboard reply that opened "Agreed on your table" and closed "Can we use
the after-costs query?").

DO measure a message for someone else when you write it, before you send it or show it to Simon,
and again before sending it by any route the hook cannot see (a `codex-app` run, `gh pr comment`,
`gh api .../replies`); an approved draft that fails the measure otherwise goes out with words he never saw.
Use the same measure the hook uses: `python3 ~/.agents/bin/outbound_message.py check <draft-file|->`.
DO send a test of an outbound message only to Simon's own self-DM (`selfSlackDm` in `identity.local.json`), never
to anyone else. Simon, 2026-12-03: "if you need to test you can use my simon dm ie self".
Length and shape get a note; no program refuses, cuts or splits a text for them. On a Slack or Gmail send the hook does refuse
words he never uses (§ His voice), a broken table and an action block with a step missing, and it holds a relayed or
headless send that names no ask of Simon's (`references/parallelization.md` § Agent roles). Shared channels count as human.
An exact draft he saw passes on his typed send word, whatever its words or table. No file or marker an agent writes grants that.
Simon's own ask to send or reply is the approval: send it after the check and report the exact text
with its link; show a draft first only when he asks to see it or did not name the recipient
(`references/connectors-setup.md` § Official account connectors and completion messages).
DO run the check in the same turn as drafting, before any draft is shown, so the text he approves is the text that can go
out. An Orchestrator relaying a worker's draft checks it before relaying it. Once he answers "send", send that exact text
unchanged, long or not. DON'T shorten an approved draft after his word; the changed text is one he never saw.
Evidence (2026-12-03): a 9-line Slack draft was refused after his "send", its shortened version was refused as unapproved,
and Simon posted it himself.
TEST: a long draft is cut before it is shown; an approved draft goes out unchanged.
WHY: a teammate reads the notification preview and the first lines; a long message from Simon reads
as a long instruction from him.
TEST: every message to someone else opens with the ask or verdict and holds only what the reader needs, or the full text Simon asked for.

## Feature and PR answer

The rule lives in `rules/communication.md` § Answer first. DO answer any question about a feature or a
PR (what it does, is it safe, should I merge, does it make sense) with these five parts, one bullet
of at most 20 words each, unasked, under line 1; the evidence behind a part goes behind its link or in a file:

1. **How it works:** the behaviour in plain words across the user's scenarios: first time, sign-out
   and return, another person on the same device or account, a failure, a slow network. State it up
   front, then confirm each scenario against the code (file and line) or a test; an unconfirmed one
   says so.
2. **Before/after user story:** what the user sees and does today, then with this change, in one
   line each (§ Before/after TLDR for the PR body form).
3. **Safety, with evidence:** no regression on production, happy or payment paths (the test, walk or
   prod read that shows it); added user-facing latency measured in ms on the changed path, or
   `unmeasured` with the reason; logging and telemetry off the user's critical path (fire-and-forget,
   failures swallowed).
4. **Best practice:** the industry-standard way to do this, with one or two primary sources
   (`references/research.md` § Source order), and where this change departs from it.
5. **Merge or cancel:** one verdict, and the benefit against today in numbers (users, revenue,
   errors, ms, from prod data or a measured run, `references/research.md` § Who benefits if you act on
   this?). A part that cannot be quantified names what would measure it.

TEST: the answer has all five bullets; part 3 names its evidence; part 4 links a primary source; part
5 holds a number or names the missing measurement. WHY: Simon appended "research best practices
online", "won't regress prod or payment paths", "before and after", "safe to merge or cancel?" and a
scenario-by-scenario spec of how a feature should behave to feature and PR asks in 13 or more of 17
sessions in the 14 days to 27 Nov 2026, because answers outside the full workflow skipped them.

## Data table

Simon's words, 2026-12-14: "i've noticed that you're breaking md tables formatiing here and on prs so fix config".

**DO keep terminal-chat tables outside list items:** rows start at column 0, and text following
one starts at column 0 after a blank line. `outbound_message.py check-markdown <draft>` flags
indented rows and text glued to a table as an indented continuation; it does not reject adjacent
ordinary prose merely for missing blank lines. Fenced examples stay literal.
**DO judge PR tables by GitHub's own renderer.** Run `outbound_message.py check-pr-markdown <body-file>
--context <OWNER/REPO>`: it calls `gh api /markdown` with `mode: gfm`. The fetched PR-body gate compares
intended tables with actual `<table>` elements in GitHub's `body_html`. Missing rendering fails;
blank-line style alone never does. An unavailable renderer is unverified, never a broken-table claim.
TEST: the indented chat/Folding in example fails, while a PR whose GitHub HTML renders its table
passes even with adjacent prose (the #1967 false-positive control).

The pointer lives in `rules/communication.md` § A message to someone else. This section owns the shape of any table
that goes to Slack, a chat or an email, and of any figures table shown to Simon.

DO render a table sent to Slack, a chat or an email as a friendly table IMAGE, never a markdown table
(Slack does not render one). Build it as HTML, screenshot it to PNG with headless Chrome for Testing
(binary: `~/.agents/bin/test-browser.sh path`), and use the dataviz skill's palette and status rules.
The image holds two tables:
1. WHAT CHANGED: before and after per row, the changed cells highlighted, plus a text label ("Cut",
   "Up", "Same") beside the highlight. Never color alone.
2. THE EVIDENCE: the figures that justify the change, the deciding rows highlighted, the best value per
   group in bold.
Under them, one footer line: the date window, the source, and what is excluded (test devices, a
named offer). Keep the width near 880 px so a phone shows it without zooming.
DO view the rendered PNG yourself and fix clipping before use, then show Simon the image and the
message text for preview before sending; the message text carries the ask on line 1 per § Message for
someone else, and the image carries the numbers.

DO keep ONE table per question. Name every money column by its source (card sales, a named offer,
refunds), and give a buyer column for every source the revenue counts, plus an "All buyers" column
drawn from the same sources as the revenue. Reconcile each row before sending: re-derive one revenue
and one buyer cell by hand from the raw rows.
TEST: no row shows 0 buyers with revenue above 0 unless a column names that revenue's source, and no
rate column contradicts a count column in the same row (the fix for a readout whose "bought 0" row
carried revenue from an offer the buyer column left out, which a reader caught twice).

DO phrase an ask for an action Claude has the access to run as a yes for Claude ("say yes and I'll
switch X off"), never as a step for Simon to click. TEST: no `Your call` step tells Simon to change a
setting Claude can change.

DO keep a markdown table shown in the terminal to at most 5 columns, each cell a number or at most 5
words; put the evidence for each row in numbered lines under the table. TEST: no terminal table has a
6th column or a cell over 5 words (the fix for a ranked list whose wide evidence column broke the
terminal render and had to be re-sent).

DO end the hand-back of any speed, cost or capacity change with a before/after table, unprompted: one
row per measured stage, Before, After and the % change, plus each side's sample size (the baseline
window and run count, the after run count). Label an after figure from fewer than 5 runs as early.
TEST: a performance hand-back names a % per stage and both sample sizes before Simon asks for them
(the fix for a CI speed-up handed back as minutes, whose % saved had to be asked for twice).

## Automated message

The rule and TEST live in `rules/copy-quality.md`. This section holds the shape for a message a bot,
alert or scheduled job posts. DO copy it; the `[text](url)` links carry every id:

```
Checkout errors up 4x in the last hour

Card payments fail with a timeout since 14:05. Web only; the iPhone app is fine.

1. [Open the failing function's logs](https://logs.example.test/fn/checkout?window=1h)
2. [Roll back the 13:58 deploy](https://ci.example.test/runs/123/rollback)
```

Thread reply: cause, raw evidence (queries, API responses, sample rows), and anything else the
person reads only after deciding to act.

WHY (moved from `rules/copy-quality.md`): the fix for an ops bot whose alerts ran summary, cause, raw
API evidence and action links in one block and typed every id twice.

## The glance test — what every block must pass

Simon's words, 2026-12-10: "What is this about? I don't know what you're talking about."

Simon reads these while switching between several things at once, so a block that needs a run-up has
failed. Each one has to answer, at a glance: what is this about, what is happening, what does it do.

- **Name real things.** The actual screen, button, message, route, collection, field, flag, command.
  Never "the relevant page" or "the appropriate handler". A generic noun is what makes a report
  unusable at a glance, because it forces a lookup.
- **One line per step.** If a step needs a paragraph, it is two steps or it is detail that belongs
  outside the block.
- **No rediscovery.** Never assume the reader remembers the context. Say what the thing is before
  saying what happened to it.
- **Actionable, not narrated.** Every block ends in something the reader can do: approve it, ask a
  named question, or request a specific change.

## Before/after unit

Simon's words, 2026-12-10: "show me before after screenshots of proposed change".

The one owner of how any BEFORE/AFTER is shown: a proposal or decision card
(`/sk:work-ask-reply-in-full-before-after-artifact`, `bin/decision-artifact.py`), a mockup plan part
(`/sk:ship-mockup-before-after`), a PR evidence pair (`/sk:ship-screenshot-changes`,
`references/screenshot-review.md` § PR evidence template), a plan delta and a row of § Before/after
TLDR. Each consumer points here and restates none of it.

**DO make each unit show ONE proposed change, titled with that change in 2-6 words** (e.g. "Outside
workouts count for streaks").
**DON'T title a unit with an option label or a bare topic** ("Streaks", "Ship as built", "Suggest to
<person>", "Option B", "Keep current"): the reader cannot tell what Accept takes.

**DO show, visible without expanding, in this order:**
1. A one-line context TLDR: what changes, who sees it, the consequence.
2. On a decision card, one line each: `Accept:` what ships or happens, `Decline:` what stays.
3. BEFORE, the exact current state, and AFTER, the exact state once accepted.

DO show BEFORE and AFTER as real screenshots when the change touches a visible surface; a not-built
AFTER is a labelled Preview rendered from the real app code or screenshot. Otherwise write
them as concrete text with real values, e.g. `Streak day: plan workout + calorie goal` →
`Streak day: plan workout OR a 20+ min outside workout, + calorie goal`.
DO put context the TLDR cannot hold in one collapsed Details, and add none when the TLDR covers it.
**DON'T split one decision into mirror units** (keep vs change, ship vs defer, suggest vs build as
is): one unit, and its Accept/Decline control decides it. Two genuinely different changes are two
units, each with its own BEFORE and AFTER.
DO give a PR evidence pair a BEFORE caption saying what happens on the base and an AFTER caption
saying the result, never the same text; its heading and at most one line above it follow
`references/screenshot-review.md` § PR evidence template.

NUMBER: 1 change per unit; title 2-6 words; TLDR at most 25 words; Accept and Decline one line each.
TEST: reading one unit alone, a reviewer names what changes and what Accept does; every unit carries
a TLDR, a BEFORE and an AFTER; zero titles are option labels; zero pairs of units are the same
decision. The card builder refuses a feedback card that breaks this, and `bin/pr-evidence.py` refuses
a blank or identical caption pair (the fix for a decision board whose first two cards,
"Streaks: suggest to <person>" and "Streaks: ship as built", each held one sentence and no
before/after).

## Before/after TLDR

**DO open every PR body with `## TLDR`, above `## 🚀 Deploy TLDR`, holding exactly two parts** (a PR that
answers a report adds its `Not followed:` lines: `references/screenshot-review.md` § PR evidence template):
1. A `| Change (biggest impact first) | Before | After | Why |` table, one numbered row per
   behaviour a user or the system shows or does differently against the CURRENT base (a behaviour
   the base already delivers is no row). Order rows by impact: people or money affected first, using
   the real production count where one is known (e.g. "10 people in 10 days, none bought"). Write
   each cell as a person would say it: the screen, the words they see, what they can do, no code
   names. The changed value is **bold**; a neighbour a reader might assume moved reads `unchanged`.
   `Why` is last: the one-line reason the new behaviour is right.
2. One line starting `**Do:**`, after a blank line (GitHub folds an unseparated line into the
   table): the reader's action (merge, review a named file, decide a named question) plus the one
   fact that makes it safe or risky.

**DON'T add a prose paragraph, an intro line, or a row restating a section below.** NUMBER: each
cell at most 25 words; above 15 rows, fold the lowest-impact ones into one last `Smaller fixes` row.
WHY: Simon opens a PR and decides from this block alone; every section below is detail on demand.

**DO print the same table, unprompted, in the chat hand-back of every PR or change,** straight after
line 1 (`rules/communication.md` § Answer first), re-derived from the final head: the table is
not a bullet and does not count against the 5-bullet cap. **DON'T wait for "give me the before and
after".** TEST: every hand-back naming a PR or a finished change carries the table, and its rows match
the PR's `## TLDR` (the fix for a 14-row change table Simon had to ask for by name).

```
| Change (biggest impact first) | Before | After | Why |
|---|---|---|---|
| 1. Paid-plan searches (server cap) | 50 a week; 30 members hit it last month | **200 a month** | Members on long trips ran out mid-week |
| 2. Counter resets | every Monday | **on the account's start day** | One period per member, matching the bill |
| 3. Free plan | 5 a week | unchanged | Out of scope |

**Do:** merge. The migration applies itself; no current member is refused.
```

TEST: the fetched PR body's first heading is `## TLDR`, it holds a table whose header names Before,
After and Why in that order, and a `**Do:**` line, and nothing else before `## 🚀 Deploy TLDR`.
`bin/pr-landing-gate.py` owns the heading names.

## Part verdicts

**DO hand back, and post under `## Part verdicts` in the PR body, one row per separately-decidable
part `/sk:work-does-this-make-sense-to-build` named, re-derived on the final head of every Standard or
Deep build, adopt or rebuild; a Light one (`references/testing-strategy.md` § Size the checks to the
change) posts no table and convenes no judges:**

```
| Part | Verdict | Mainstream practice | Regression evidence | Claude judge | OpenAI judge |
|---|---|---|---|---|---|
| 1. Retry failed sync calls | BUILD: 4% of calls fail once, then succeed | Capped backoff with jitter ([AWS](https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/)) | 3 changed files, base and head suites PASS | agrees | agrees; caps total wait |
```

- **Verdict:** the skill's verdict plus the one fact that decided it.
- **Mainstream practice:** the widest-adopted approach to the same problem, one primary-source link
  (`rules/engineering-standards.md` § Choose mainstream, widely-adopted tools); a part that departs
  from it names why. A part with no outside analogue links the repo file whose convention it follows.
- **Regression evidence:** the part's rows from `references/testing-strategy.md` § Regression check;
  `pending` only before the build.
- **One judge column per provider** (`references/research.md` § Independent judges), each holding that
  judge's own position.

NUMBER: one row per part, each cell at most 20 words. TEST: every Standard or Deep build, adopt or
rebuild hand-back and PR body carries the table with a link in every Mainstream practice cell and a position in every
judge cell.

## Block 1 · User journey

Simon's words, 2026-12-15: "Give me more context of like a user journey for this so I can understand it."

The short, human-readable walk of what the user actually does and sees, from the moment the feature
becomes reachable to the moment they get the result. It goes ABOVE the technical detail, always, not
only when it is asked for.

Four parts, in this order:

1. **The journey** — numbered steps in the user's terms. Each step says where they are, what they
   do, and what they see back. Name the real screen, button and message, never "the relevant page".
2. **What they experience while waiting** — a step that takes time is a step in the journey. Say
   what is on screen during it and how they learn it finished.
3. **How it works underneath** — two or three lines, only enough to make the journey believable.
4. **The assumptions this rests on** — everything that must already be true for the journey to
   happen at all: a setting already on, a plan tier, a webhook already firing, data already
   present, a person who has to act. List them plainly; each one is a thing that can be wrong.

This is what makes a proposal judgeable before it is built. A plan described in components reads
as fine right up until someone tries to use it; the same plan described as a journey shows the
missing step immediately. The assumptions list is the other half — a journey that only works
because of an untrue precondition is a journey that will not happen.

## Block 2 · System journey

The same work described as what the machine does, in the order it does it, still in plain language.
Its job is to make the mechanism judgeable by a human who is not going to read the diff, and to sit
next to Block 1 so the two can be compared.

Five parts:

1. **The trigger** — what starts it and where that lands first. A click, a webhook, a cron, a queue
   message, another service. Name the real entry point: the route, the function, the handler.
2. **The steps** — numbered, one line each, in execution order. Each says what runs, what it reads or
   writes, and what it hands to the next step. Name the real collection, endpoint, queue or flag.
3. **Where it can stop early** — every branch that ends the flow before the result: a guard, a gate, a
   permission check, a validation failure, a retry that gives up. For each one, say what the user sees
   when it stops there. This part carries most of the value, because a silent stop is invisible in
   Block 1 and obvious here.
4. **What it touches outside itself** — external calls that cost money, hit a rate limit, or depend on
   a service in another repo. Anything with a deploy order attached belongs here.
5. **What it leaves behind** — the state written when it finishes: the field set, the record created,
   what happens if the same trigger fires again.

**Then cross-check the two blocks, and report the mismatches.** Line the numbered user steps up
against the numbered system steps:

- A system step no user step covers means something happens that the user is never told about.
- A user step no system step covers means the journey promises something the mechanism does not do.
- An early stop from part 3 with no matching user-visible outcome is a silent failure.

List each mismatch as one line, and say plainly when there are none. This comparison is the whole
reason the two blocks sit together; a report that prints both and compares neither has skipped the
work.

## Block 3 · Changes on this branch

What is new relative to the base, for someone who has not been watching. Diff explicitly and name the
scope, so it is trustworthy rather than asserted: a branch against its base
(`git diff <base>...HEAD`, with the commit and file counts) or uncommitted work in progress
(`git status --short` plus `git diff HEAD`, said out loud as uncommitted). When both exist, report
them as two groups rather than one list.

- **One line first** — what this branch adds, in the terms of the person who asked for it.
- **A table, grouped by what it does for a person**, not by directory: what changed, where it lives,
  and what is now possible that was not before. Group by capability so one row is one idea.
- **New surfaces, called out separately** — a screen, a route, a setting, an env var, an index, a
  migration, a new dependency, a new permission. These are the rows that need an action from someone,
  so they never get buried in the table.
- **What did NOT change that someone might assume did** — the neighbouring feature left alone, the
  setting that still defaults the old way. One line each, only where the assumption is likely.

## Block 4 · Change near money

Only when the change touches or opens a payment path: a checkout, a paywall, a plan gate, a price or a
billing webhook. It goes beside Block 3 in every hand-back, unasked. DON'T wait for "do the paywalls need
testing?"; the diff already answers it.

1. **One line first:** `Payment files changed:` followed by the list from `git diff <base>...HEAD` over
   the payment code, or the word `none`. Write `none` out.
2. **A table, one row per entry that opens the paywall** (a screen, a button, a route, a limit that
   now reaches it, new or changed), with these columns: the entry, what happens after paying (the
   redirect, the webhook, the entitlement write, the screen they land on), and the one check it needs
   (a test-mode checkout, a replayed event, a named test).

3. **One row per account state that can reach a pay button**, with the server's precondition and the
   production press-to-session rate, per `references/testing-strategy.md` § Layering and coverage
   arguments.

TEST: a change that reaches a payment path hands back this line and table, and a row exists for every
entry the diff changed (the fix for a hand-back that left the paywall question for Simon to ask).

## Background-event turns

An agent's or another session's message, a timer or monitor, a task notification and a Stop-hook feedback turn start a turn Simon did
not write. He isn't waiting on it, and every text he didn't ask for is one more to scroll past when he looks. Send nothing, or one line
naming the new fact, an outcome such as a verdict or a merge included. What he needs when he is back goes in the plan and ledger, and the
answer to his next message carries it once (§ Needs you). Said at once, one line each and once: a new failure, block, risk or cost, a
step only he can take and a promised time that moved. An alarm (money lost, something removed or broken) goes with its second reading,
else it says `one reading, being checked`: three taken back within minutes had reached him on a worker's first reading. Whole, as on
his own turn: a result he still waits for (§ Answer the prompt). An agent's message that lands in the middle of his turn changes nothing
he is owed: his message still gets its answer. Such a turn takes no `Priority:` line, `PR status` block or `Needs you` list. A Stop-hook
reconcile turn records the ledger note and sends no restatement. TEST: two assistant messages with no Simon message between never carry
the same `Your call` block (the fix for 7 copies of one merge ask sent on idle agent pings and monitor expiries); `bin/noticed.py` counts the
replies and words of these turns each night.

## Moved from `rules/communication.md` § Answer first

Send this session's impact on another session's work to that session (`rules/process.md` § Tell the
live session your change affects), never onto Simon's action list.

With several things waiting on Simon, line 1 reads `Action needed (2): <first>`.

Things that wait on Simon: a test, a merge word, a decision, a login, a reply. Origin of the
no-repeat TEST: 7 repeats of one block on idle notifications.

## Answer-first TEST (moved from `rules/communication.md`)

Two assistant messages with no Simon message between never carry the same block; line 1 answers him or
is `Your part: …` or `Nothing needed from you` (`Action needed: …` and `No action needed` count too); a body naming a pending item on Simon ("say merge", "your
retest", "your call", "after your") under `Nothing needed from you` fails; each pending ask is a numbered
step (a merge ask: its `Needs your ok` line, § PR status block); a message for someone else opens with the ask or verdict; each `?`, "should we" or "correct me" in the prompt is
answered above any status; a check ask's final reply has a clear yes or no; in a
native-app repo each merge or deploy ask holds its app build line (§ App build line). No closing
question offers to pause or hand back authorized work ("now, or hold?", "or would you rather do it
yourself?"); the asks that stay are a production write, a paid call, a send, a destructive step,
another owner's PR or a teammate's hold, a Deploy TLDR per-write yes, a shared deploy, a merge or
store release the session holds on Simon's word, and a product or design fork with its pick (the fix for 41 such questions answered "hold" 3 times). Every `Action needed` item, follow-up and status bullet traces to this
session's own ledger or work, unless Simon asked about the other session (the fix for a session TLDR
that listed two other sessions' PR conflicts as Simon's actions).
A message to Simon names each item by the thing itself (the feature, setting, file or check), never by
an internal plan label he has not seen in this chat (a phase or step code, an item or criterion
number); a label he typed or was shown is fine (`rules/communication.md` § For anything you write; the fix
for a hand-back whose only noun was a phase code, which Simon could not follow).

## Close-session TEST (moved from `rules/communication.md`)

A session with an item that needs Simon ends on that item and asks for the learning go; one with
nothing for him runs the end-of-session learning unasked (`rules/communication.md` § Close the session),
and the archive line follows it. A finished session's
last message has the archive line, at most 2 optional follow-ups, and no
"the next X will confirm", "worth watching" or "keep an eye on" item. No line, or the line with work
running, an unmerged session PR or an item unverdicted, fails; so does "merged" reported as done
with no prod evidence.

Open-items TEST: the message before the archive line lists every ticket the session created or
adopted that is not Done or Canceled, every found defect neither fixed nor ticketed and every promised
check, each with link, status, one line and a disposition (worked now, Simon's quoted deferral, or a
named owner told). A ticket filed with no disposition, an item missing from the list, or the line
above any such row fails. Filing a ticket alone is not a disposition. Not enforced by the Stop hook: the ledger records prompts and notes, not the
tool calls that create tickets, so a ledger scan would miss them.

Also moved from the close-session rule: stop once CI is green, deployed and a smoke on what can be
reached passed; ask no new question at hand-back unless only Simon can decide it and it blocks the
outcome. The rules for anything you write govern messages whose reader is a person.

## Loose term (moved from `rules/communication.md`)

Use the standard term from then on unless he keeps his. DON'T adopt his term silently and raise the
standard one only when he asks. Method: `references/code-best-practices.md` § Use the industry's
name. TEST: the reply naming the term precedes the first artifact.

## Links

Simon's words, 2026-12-15: "links you always need to respond with links".

Link **every mention** of a PR, issue, commit, ticket, Slack thread, CI run, artifact, preview or document to its own full URL in Markdown. Apply this to decisions, tables and grouped references, for example [#123](https://github.com/org/repo/pull/123), [#124](https://github.com/org/repo/pull/124). Reuse verified URLs from the inventory or source receipts. If the source supplies no URL, say which link is unavailable.

The status inventory and Needs you footer link PR references in questions, answers and exact reply words. Code, fenced examples, quoted tool output and literal step or line numbers remain literal. Each ID grouped in a link label matches its destination. When a source URL is unavailable, place `(link unavailable)` immediately after that mention. Stop emits no link advice and starts no reference observation.

Simon's words: "you're still not providing links alywas" (23 Dec 2026).

**DO write the link yourself, every time.** `hooks/link-display.py` adds a forgotten one to the shown reply; it refuses nothing, costs no turn and can't know what the PR does.
DON'T rely on it for a ticket of an unknown tracker or a PR of another repository: only you know where that lives.
EXAMPLE: "#123 waits" is shown as "[#123](https://github.com/org/repo/pull/123) waits".
TEST: a reply on his screen with a bare PR number of this repository = 0.

TEST: forty bare PRs flag forty mentions. Forty linked PRs pass. A bare repeat after a link and both IDs in an unlinked group are flagged.

**DO name the new local path, and what to repoint, in the same reply as any change that moves
something Simon opens himself** (a repo, an app, a folder): the absolute path, plus each tool that
bookmarked the old one (Sourcetree, an editor, a terminal tab). Before the hand-back, search each
app's own settings store for the old path, not only dotfiles: a desktop app keeps executable paths and
repository roots in its own settings. TEST:
the hand-back of a move holds the new absolute path and every app that still stored the old one (the
fix for "where is the repo?", "what dir do I open in Sourcetree?", and an app's "native binary not
found" after the `~/.claude` to `~/.agents` move).

**DO put every finished file deliverable (a PDF, report, handoff doc, image) in front of Simon in the
hand-back that delivers it:** send it with the host's file tool where one exists (SendUserFile in the
desktop app), otherwise open it behind his work (`open -g <file>`; plain `open` or `open -R` only when his message asks to see it), and name its
absolute path. DON'T hand over a relative path or a bare filename. TEST: each delivered file has a send
or open in the same turn (the fix for "where is the pdf i want to open in finder", "open pdf in finder"
and "open the pdf for me").

## Needs you

Simon's words, 2026-12-14: "ok what's waiting on me to merge".

**DO answer “what is waiting on me” with one derived `Needs you`
list.** Append the current list at the end of every orchestrator reply that changes it (not on a turn he did not start: § Background-event
turns), including removing the last item. Render it on every direct waiting-on-me ask even when unchanged. Keep explicit
“all PRs”, “full inventory”, “all workers” and an individual PR request on their existing routes below.
For routine replies this replaces the broad overview and duplicate PR status block; substantive outcomes
can precede it. A removal to zero renders `Needs you: nothing ready for your action` only with complete
current facts. Unavailable facts name the incomplete refresh; they never prove an empty list.

**DO derive scope and readiness from the existing obligation and decision ledgers.** A native typed
ask or verified human feedback reference establishes relevance; authorship, a requested-review flag,
a worker quote or an arbitrary PR number alone does not. Register the addressed feedback's handback
on its existing obligation with its source ask, current head, what changed and what to inspect.
Keep one row per actionable item, newest readiness first, using readiness time rather than PR update time.
Never maintain a second attention list or treat an agent-written handback as human approval.

**DO use `python3 ~/.agents/bin/obligations.py needs-you --root <checkout> --session <native-id>`
for the current view; add `--changed` for a changed-only reply ending.** Run `--refresh` only as the
bounded background enrichment or an explicit source refresh, never in Stop. Native tool results offer
a local pre-final read when enrichment is pending. Record an existing item's handback with
`obligations.py handback <id> --root <checkout> --session <native-id> --kind feedback|merge|close|decision`
and its `--ask-id <typed-ask-id>` or `--comment-url <feedback-url>` already present in his native request, `--head <full-sha>` and
`--link <inspection-url>`. Feedback adds `--changed <what-changed> --inspect <what-to-look-at>`; a decision
adds two or more `--option 'scoped reply=meaning'` and `--recommend 'scoped reply'`. Non-PR decisions omit
`--head`. These annotate the existing journal item; no new attention record is created.

**DO include only these completed prerequisites and human actions:**
- Feedback addressed: linked current-head handback, what changed, what to inspect and exact reply words
  to review it again. Review/preview setup follows the Reviewer route.
- Merge/close word: current-head readiness and passing required checks; only his word remains.
- Human-only decision: the complete question, each option's meaning, recommendation and exact reply words.

**DO exclude active implementation or verification, pending/red CI, missing readiness facts,
closed/merged PRs and work already in the merge queue or merging on his standing word.** Exclude before
choosing a human-facing label; an old `owner: simon` or decision string cannot override current facts.
An approved agent-doable action never becomes his next step. A review/merge wait holds that action,
not prerequisite CI/conflict maintenance; preserve explicit whole-work holds and ambiguous legacy holds.

**DO remove an item immediately on his scoped native typed action or verified execution.** Match
its action and readiness generation; a status request, quoted reply words, acknowledgement or viewing
the list never resolves it. Later completed feedback creates a new readiness generation. Preserve the
parent task until its own completion evidence exists. An unreferenced GitHub comment, CI summary or
teammate approval is not a new human instruction. Revalidate the specifically referenced feedback
and scoped native change requests. Presentation receipts store only a rendered-view fingerprint,
including the empty state, after a later verified human turn observes a native completed reply;
they grant no permission. Remote enrichment runs outside the
reply/Stop path; failed or stale observations stay unknown.

NUMBER: one linked line per item, with exact reply words; no top-N omission or duplicate `Your call`
block. A decision line includes all options and recommendation even when it exceeds the normal line cap.
TEST: `bin/obligations.test.py` covers ready-after-feedback inclusion, active/merging exclusions,
current-head and CI changes, newest-ready order, scoped action removal and removal of the final item.
`bin/work_queue.test.py` preserves whole-work holds while allowing prerequisite repair.
Practice: [GitHub notification triage](https://docs.github.com/en/subscriptions-and-notifications/how-tos/viewing-and-triaging-notifications/managing-notifications-from-your-inbox),
[GitLab to-do completion](https://docs.gitlab.com/user/todos/). The referenced-only ready filter is Simon's preference.

## Status table

Simon's words, 2026-12-10: "i want a progress bar table of all pending tasks and i want this to be the default progress check
and ordered by priority".

This section holds the rule, shape and TEST.
DO use § PR status block's substantive-state rule for any PR row here. Routine base refresh is an ending FYI.

**DO use § PR inventory for generic orchestrator status and explicit all-PR inventories.**
**DO answer an explicit full progress request or a non-PR status or progress check outside orchestration by running
`obligations.py status` yourself and rendering its table,
below the § Priority line and the `Action needed` line:**

```bash
python3 ~/.agents/bin/obligations.py status --root .
```

Run this internally; never hand the command to Simon. Expand the row limit to render every pending
human step, one line each, without a command pointer. Expect one markdown row per pending task: plan sections not done plus every open obligation (ledger
clauses, merge orders, scheduled runs, worker hand-offs), one row per #PR, sorted live > high > normal
> low, then oldest first; columns Priority | Task (linked) | Progress | State / next step | Owner |
Needs Simon?. The bar is 8 cells from stages done out of total (`▓▓▓▓░░░░ 50%`), `-` for an item with
no stages; past 12 rows the rest collapse to `+N more`.

```
| Priority | Task | Progress | State / next step | Owner | Needs Simon? |
|---|---|---|---|---|---|
| live | Checkout walk | ▓▓▓▓▓▓░░ 75% | step 4 of the walk | simon | yes |
| high | P0 login outage | ░░░░░░░░ 0% | reproduce on the local stack | mac/t3 | no |
| normal | [Settings screen](https://github.com/org/repo/pull/101) | ▓▓▓▓░░░░ 50% | reply merge 101 | - | yes |
```

- Priority and owner come from the plan section (`workflow-dashboard.py add-section --priority
  live|high|normal|low --owner <space>`); with none, the title's words decide, as `machine_allocator.py
  place` does. The levels are `references/parallelization.md` § Place tasks across machines'.
- Refresh the plan's section states first when a worker or PR moved; never hand-type a row.
- One or two bullets under the table only for what it cannot show; no prose recap.

Format: Linear groups a list by priority, Urgent first and no priority last
([project priority](https://linear.app/docs/project-priority)); GitHub Projects shows a parent as
sub-issues done out of total
([progress fields](https://docs.github.com/en/enterprise-cloud@latest/issues/planning-and-tracking-with-projects/understanding-fields/about-parent-issue-and-sub-issue-progress-fields));
Jira's plan progress is resolved children out of all children
([tracking progress](https://confluence.atlassian.com/jiraportfolioserver028/tracking-progress-and-status-940115187.html)).

TEST: a reply to a non-PR status check holds the `status` table with every pending plan row and open
obligation exactly once, highest priority first (the fix for status answers written from memory,
unordered, with no sense of how far along each task was).

## PR inventory

Simon's words, 2026-12-10: "Next to the links, give me the ready to merge verdict."

**DO put the PR’s question history below each row in status and Needs you, its Conclusion line first** (the latest
delivered answer or Simon's latest decision). `pr_status.py` collects it from every source: each Claude transcript of
the repository's checkouts and worktrees (an incremental `bin/transcript_index.py` fold, bare PR numbers included),
the signed decision ledger and the PR's comments. Give one bullet per question with its latest delivered answer
(an answer is verified when it is in a delivered final reply). Mark corrections. Show an unverified answer when no
source establishes it. TEST: a fixture transcript question about a PR yields its Q&A row (`bin/pr_status.test.py`).
**DO answer "what are the questions and answers" for a PR with the questions he typed on it, in his words,** each with the
answer he got and the later correction, as `pr_status.py` prints them. DON'T write generic questions of your own. TEST: every
question in the reply is a `Q:` line of that run.
**DO print the status as three tables, each open PR of his in exactly one** (Simon, 2026-12-24: "the 1st table is the ones that need
tending to. The 2nd is the ones which are being worked on. And the 3rd" is the auto-merge list, "Just the merge order"):
1. **Needs you**, `PR | Your words and the answers | What you reply`: he must answer, test or say merge or close now, with a PR or without one.
2. **Being worked on**, `PR | Your words and the answers | What is left | Ready about`: no question to him in it.
3. **Merges by itself**, `PR | Your words and the answers | Still open | Merges about`: GitHub's queue first, then auto-merge, then his merge words, oldest first.

Tables 1 and 2 stand by the effect number in each PR body (skill `ship-pr` § The Effect line), buyers lost now first, then the largest gain;
without a number, below those, by step: payment and paywall, sign-up, first result, upgrade, keeping members, the rest. A PR to close, or folded into another
open PR (`closes with #N`), stands last in its table. Other people's open PRs follow, one line per person.
**DO show every message of his about that PR, oldest first, with the whole reply that decided it under it, else "not answered yet"**
("I want the verbatim questions and answers"): dictated ones, ones typed while you worked and ones in the Reviewer's chat too. Of a message about several
PRs each row holds the part on its own PR (Simon, 2026-12-28: "show the questions and answers for each one ... so i can see the history up till now and decide").
An answer over 1,500 characters says that it is cut. DON'T cut, summarise or shorten his words, or print "+N more". Being behind main or in conflict with it is routine, never the reason a PR is not ready.
**DO give every ask to him three things, in the row and in chat alike: a question a stranger understands, a link to what he should look at, and what each
reply does** (Simon, 2026-12-24, on a row that said only "build it": "is there a decision required from me? ... give me the things to make the
decision as well"). No real choice for him: decide it, say so, and leave the row out. A look or wording choice waits in table 2 until its picture exists.
**DO keep every open question to him in table 1 until he answers it, also one that has no PR** (Simon, 2026-12-28: "the needs you section should not only
have things which have PRs, but also things that need me"). `bin/asked_questions.py` writes each ask with reply words down when the top Orchestrator's reply
is sent; its first time stays and a repeat only adds text. The row stands by effect, then the oldest first, says when he was asked and how many days ago,
and names what is missing. The print ends by asking each one again, short and numbered.
- Only his plain word closes it by itself: a reply word that belongs to one open question; "yes" or "no" when your newest reply or status asked just that question; a reply word behind its
  number in your newest list; "all your picks" for your newest questions or the status. A question kept by mistake costs one line, one closed by mistake is lost.
- DO read each row that says "You wrote about this, and it was not read as an answer": he decided there, so close it with `--evidence "he typed: the second one, so long text"`
  (his words and the reply word they mean; without that word a repeat opens it again), or ask it again alone.
- DO give each question reply words that name it (`bench yes`, not `yes`). With common words each new wording becomes a row of its own.
- DO close one that his later order made pointless: `asked_questions.py show` gives the id, then `obligations.py close <id> --evidence "withdrawn: <why>"`.
- "Don't merge #N yet" in your reply takes back your older ask to merge it. Ask again once it can merge.
**DON'T rebuild or edit the tables by hand.** A wrong row: say so under the tables and repair its source. The renderer includes each open question and its reply words; Stop does not compare the delivered text.
**DO read Ready to merge from live GitHub state plus a worker READY report or gate PASS at the current head**, beside
the native merge handback; a draft, red check or required review keeps it No.
**DO give each item waiting on Simon's choice a self-contained question in its row and in the end block:** what the
choice is about in 8+ words, each option with its consequence, the recommendation, the exact reply words.
`obligations.py handback --kind decision` requires `--question`. These remain writing and handback checks, without a Stop correction.
Show each research or review finding as added, not added with its reason, or unverified. End with **Ready to merge: Yes/No**, why, and what was added. Missing work and active workers keep the verdict No.

**DO run `pr_status.py --orchestrator --root <checkout>` for generic orchestrator status.**
It prints the three tables, the time his words were read and each ask that belongs to no PR. Add `--details` for the grouped rows
below only when he asks for more. When it says that chats changed since then are not read yet, run it again before you send the table.
Show every authored open PR once. In the details below the table, lead with verified actions, then merges under way, work with its owner, and grouped stale or conflicting rows.
Use the native handback for feedback details, decision options, recommendation and reply words. A missing handback leaves the PR visible with its verification outstanding.
Routine base refresh waits until merge preparation. Use `--pr <number>` only for an explicitly named individual PR.

**DO keep every open ask for Simon in the newest `~/.local/state/agents/worker-reports/questions-*.md`:** `pr_status.py` reads
the open question and its `My pick` column there and in your own replies. Write a table row (Reply, Question, Look at, What each reply does, Pick) or a line with the PR
number and the question, then each reply word in backticks, `(rec)` behind your pick, a colon and what it does, and a link to the picture or preview.
`pr_status.py` names each ask that lacks one of these, in its row too ("Missing here: ..."); one with nothing but a reply word of its own waits in table 2.
`merge`, `close`, `hold`, `leave`, `changes` and `keep` explain themselves; a close says why. Put a PR that needs nothing from him under a heading
that says "nothing needed yet". TEST: `Actionable (N)` equals the number of PR rows in table 1.
A bare merge choice (`merge 12` / `hold 12`) is not shown while its PR has conflicts or your newest answer says not to merge yet: ask again once it can merge. Every other choice keeps its pick.

**DO answer an explicit all-PR inventory request with every open PR authored by Simon in the current repo, plus PRs
requesting his review and PRs this session pushed, deduplicated by repo and number.** An explicit
subset ("status of #101") narrows only that answer. Session scope never narrows "all PRs".
Use the authenticated account from the repo's resolved connector route; verify identity first.
`gh pr list --author @me` defines the authored scope; its default row limit is not a complete list.
Run `python3 ~/.agents/bin/pr_status.py --root <repo> --gh <resolved-cli> --session-pr <N>
--snapshot <local-json>` internally, repeating `--session-pr` for each session-pushed PR.
The script uses the GitHub CLI's paginated API, checks the fetched count against GitHub's total,
and includes authored PRs merged today in local time. A failed or truncated read is an incomplete
inventory, never an empty list. Keep snapshots and account names local, outside committed files.

**DO render one linked row per PR: PR | State / reply words | CI | Owner.** Keep every row,
including drafts and PRs stale over 7 days; no `+N more`, top-N, or five-bullet cap applies to this table.
State each as merged today, merging, ready for his word (`merge #N`), needs his decision, being built
with work remaining, blocked with real reason and owner, or draft parked; append `stale >7 days`
when its last update is older than 7 days.
Unknown CI stays unknown. Green CI alone never proves ready: use `--evidence <local-json>`
keyed by PR number with `head`, `owner`, `ready`, `gate`, `merging`, `blocked_reason`, `decision` or
`remaining`; readiness needs the current head, landing gate PASS and passing checks. Without proof,
name the remaining verification and owner. Group by substantive state, never GitHub's base status;
put routine base refresh only in an ending `(needs main merge at merge time)` FYI. A status request
grants no merge permission; the merge flow still refreshes the base and runs its required new-head checks.

**DO derive the reply from that inventory and verify the final draft before sending:**
`python3 ~/.agents/bin/pr_status.py --snapshot <local-json> --verify-answer <draft-file>`.
Its exact-once check rejects any missing authored, requested-review or session-pushed row.
Use this table instead of a second session-only PR status block for this answer; ordinary hand-backs
retain § PR status block. Keep the session scope for non-PR status answers only.
TEST: `bin/pr_status.test.py` rejects the reported 13-row session subset of 24 authored open PRs,
retains extra review/session PRs, checks pagination and refuses readiness from CI or an old head alone.
Practice: [GitHub CLI PR filters](https://cli.github.com/manual/gh_pr_list),
[API pagination](https://cli.github.com/manual/gh_api). The all-PR scope is Simon's preference.

## Orchestrator overview

**DO answer an explicit "what are all my sessions doing" full overview with these
groups, in this order, omitting an empty one, below the § Priority line and the § Status table:**
- `Waiting on your word`: ready and green; the exact words in a code span (`merge #N`), or the decision.
- `You walk later`: a preview or device check only Simon can do; the link and what to check.
- `Being finished`: a worker is on it; its space (`<machine>/t<N>` or the space name) and the stage.
- `Other sessions working`: spaces running tasks this orchestrator did not dispatch, one line each.
- `Not started`: queued, with the reason it waits (placement exit 75, a dependency).
- `Parked`: held by Simon's word or a blocker, with the next step.

One line per item, at most 20 words, every PR as `[#N short title](url)`. Build it from a fresh
`herdr-app ls`, `hc read` of each busy space and `gh pr view`, never from memory. A hand-back that also
touched PRs ends with § PR status block after it.
TEST: every live Herdr space and every open plan row appears exactly once; every `Waiting on your word`
line holds the words to type.

## PR status block

The pointer lives in `rules/communication.md` § For anything you write. This section holds the rule, shape and TEST.

**DO report a PR's substantive state:** done/ready with ship gate and CI passed, needs Simon's exact
decision, being built with what remains, or blocked with the real reason and owner. Bringing main in
is the routine last step, never a primary state or a task for Simon. Do not group a PR under
`Needs main brought in`, `behind main`, `conflicts with main` or `DIRTY`. A gated, CI-passing PR stays
`ready (needs main merge at merge time)` when its base needs refresh. Put that FYI at the end only.
Keep the merge-time base refresh and all required checks; the status wording skips none of them.
TEST: `bin/pr_status.test.py` renders a DIRTY, conflicting but gated PR as ready with the ending FYI,
while keeping actual missing decisions, failed CI and provider access as substantive work or blockers.

**DO use § Needs you for changed reply endings and § PR inventory for generic status and explicit all-PR requests.
For other hand-backs, end every reply to Simon (not a turn he did not start: § Background-event turns) in a session that
opened, pushed, reviewed or merged a PR with one `PR status` block: each such PR once, under its state, as a markdown link with its full URL and a
short title.** Simon then never has to ask which PRs are merged, merging or waiting on him. Groups, in
this order; omit an empty one:
- `Merged`: merged this session; the short merge sha and whether the deploy was verified.
- `Approved, merging`: Simon's merge word given, in the queue or waiting on CI; what it waits on.
- `Needs your ok`: ready, green, landing gate PASS; what it does in one line, then the exact words to
  type in a code span, `merge #N`.
- `In progress`: being built or checked; what is running.
- `Deferred / blocked`: the reason and the next date or step.

```
PR status
Merged
- [#1481 Upgrade wall logs its close](https://github.com/org/repo/pull/1481): 5b6c466, deploy verified
Approved, merging
- [#1495 Bot runs on the shared config](https://github.com/org/repo/pull/1495): in the merge queue
Needs your ok
- [#1498 Bare links keep punctuation outside](https://github.com/org/repo/pull/1498): cleaner alert links. Type `merge #1498`
In progress
- [#1500 Paywall copy](https://github.com/org/repo/pull/1500): e2e suite running on the pushed head
Deferred / blocked
- [#1444 Reader swap](https://github.com/org/repo/pull/1444): waits on the owner's cost review, 1 Dec
```

Put it after the issue bullets and the end block, as the message's last block (the archive line, when
due, follows it). Line 1 `Action needed` names each `merge #N` the block asks for; the `Needs your ok`
lines are those merge asks' numbered steps, so DON'T repeat them under `Your call`. Each PR takes one
line of at most 20 words besides the URL; block lines do not count toward the 5-bullet cap. Group a
PR by its state at send time (`gh pr view <N> --json state,mergeStateStatus,autoMergeRequest,url,title`),
never from memory. It replaces the old `Merge list:` line: DON'T write one.
TEST: outside the orchestrator inventory and Needs you routes, every PR this session opened, pushed, reviewed or merged appears exactly once in the block, as a
link; each `Needs your ok` line holds `merge #N`; the message holds no `Merge list:` line (the fix for a
long session whose hand-backs mixed merged, queued and waiting PRs on one `Merge list:` line until
Simon asked "which prs are approved and to be merged and which ones need my ok").

## Pasted example (moved from `rules/communication.md`)

Simon's words, 2026-12-22: "i caught this luckily but there are more probably which i didn't catch so this was just an
example".

**DO read a concrete prompt or example Simon pastes as an illustration of the intent, and act on the
rule behind it — not the example's specifics.**
**DON'T build the example verbatim, and DON'T ask him to confirm its specifics.**
TEST: a reply that treats a value from his example as a literal requirement, or asks him to confirm
one, broke the rule.

## Words that read as AI-written

The rule and its reason: `rules/copy-quality.md`. This is the list it points to, for a last look over a text, not a filter: judge the sentence.

**Banned constructions:**
- `It's not just X, it's Y` / `Not only X, but Y` / `No X. No Y. Just Z.` — fake insight.
- Question openers: "Are you tired of…", "Have you ever…", "Ever wondered…".
- Hedging throat-clearing: "It's worth noting that", "At its core", "In today's fast-paced world",
  "Let's dive in", "In the realm of".
- Filler transitions: moreover, furthermore, additionally.
- Engagement bait: "tag a friend", "comment below", "don't miss out".
- Empty summary paragraphs that restate what was just said.

**Banned vocabulary** (inflated verbs / dramatic nouns / consultant-speak): delve, leverage, utilize,
streamline, unleash, robust, harness, unlock, empower, elevate, scalable, holistic, revolutionize,
transformative, game-changer, synergy, cutting-edge, innovative, seamless, paradigm, tapestry, realm,
foster, pivotal, underscore, crucially, meticulously, embark, beacon, testament, navigate, journey,
supercharge, effortless, world-class, best-in-class, state-of-the-art, professional (as a filler
adjective — "professional-looking"), boost, ROI/return on ad spend, solution (as a product noun).

**A personal project already encodes this** in a dedicated prompt-format module (`BANNED_WORDS`,
`BANNED_PHRASES`, `BANNED_PATTERNS`) because it enforces it on every generation. When working in
that repo, treat those constants as the source of truth and keep this list in sync with them. If a
project has its own ban list, that list wins.
