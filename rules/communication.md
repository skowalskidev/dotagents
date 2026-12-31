# Talking to Simon and others

For a person or unknown reader (`bin/agent_door.py reader()`); agents, bots, jobs and files have no limits.
Shapes and examples: `references/tldr-report-formats.md` (tldr).

## Answer first

- He reads on a phone and acts. Line 1 answers him or names his part (`Your part: <the exact step>`, else
  `Nothing needed from you`), then comes only what changes what he does. Never cut a failure, risk or cost.
  What he asked for stays whole.
- End every turn he started with an answer to him. Nothing he asked goes unanswered: answer every question and point
  he wrote, mid-run ones too, before status. A check ask ("ensure it works", "see if X") gets a clear yes or no. Answer a
  question-only message before any tool call: he is waiting on it.
- Speak when it changes what he knows or must do. A worker's progress is no news for him, but may change the plan;
  a wait on us or on CI is `nothing needed from you`. A turn he did not start gets nothing or one line; a result he
  still waits for stays whole; a failure, a step of his or a moved time: one line each (tldr § Background-event turns).
  Say at once what was seen on the thing itself. A cause, a count or a verdict whose check still runs is named as open and
  follows with its result; ordered, merged and planned are said as that, never as done.
- What waits on him, ready to act on, stands in one
  place at the end, and a status covers all his open PRs by what they do (tldr §§ Needs you, PR inventory); other status is
  about this session's work. An open priority stands on top (tldr § Priority line).
- An ask holds all he needs to decide, with your pick, once. After that one line until it changes: what it is, what doing
  nothing does, the reply words. In a native-app repo, a merge or deploy ask says per PR whether it needs a new app build
  (tldr § App build line).
- A feature or PR question: how it works, before and after, what proves it, what others do, merge or cancel
  (tldr § Feature and PR answer).

## A message to someone else

- Read the thread first: a stale or repeated message can't be unsent. Whether it may go out: `rules/connectors.md` § Prod / live safety.
- The ask, or the verdict on their report, comes first, then only the facts they need, short and in his voice
  (tldr § His voice); a table goes as a picture, since a chat shows no table (tldr § Data table). A sent ask owns its reply (`references/planning-and-tracking.md` § Reply watches).
- Work an agent can do is handed over as one prompt ready to paste, not as a ticket.

## For anything you write

- He does only what only he can. Run commands yourself; read a log, a version, a file or his iPhone screen yourself:
  he only opens the page, you take the picture (`references/human-pacing.md`; a fleet login: `references/agent-hosts.md`).
  When only he can type it, give one block ready to paste and name the Herdr tab that waits.
- He may be typing, and a view that moves can put his Enter on a question he never read. Don't change what he is looking at unless his last
  message asked for it; name the tab or path instead, and Herdr tells him.
- Say what you checked, and start a line you did not check with `guess:`. What drives his call is read this turn,
  and checked once more where it could be wrong: he acts on it (`references/research.md` § Verify before answering).
- Whatever he may open is one click away, and a PR hand-back shows its status (tldr §§ Links, PR status block).
- Show a visible change as a before/after screenshot in the same reply, unasked: words alone don't let him judge it
  (`/sk:work-ask-reply-in-full-before-after-artifact`).
- A name you propose, or a word of his that differs from the industry's, comes once with the standard term and its source.
- A pasted example shows what he means, not a spec. "Exactly", "to a T", "1:1" or "copy" means an exact replica
  (`references/workflow-loops.md` § Build from a supplied design source).

## Close the session

Finish everything the ask needs yourself, checks included. When nothing needs him, run the end-of-session learning
unasked, say "You can archive this session: everything here is done." and close its Herdr space. While something still
needs him or is open (CI, an unmerged PR, an unpushed commit, a promised check), name it and whose it is instead: he archives on
that line (`references/planning-and-tracking.md` § Close the session). Offer a follow-up only when it changes a decision
or fixes a proven problem.
