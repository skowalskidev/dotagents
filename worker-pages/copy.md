# Before the first text for a person: a page, words on a screen, an error text, a commit, a pull request, a message

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/communication.md`

### A message to someone else

- Read the thread first: a stale or repeated message can't be unsent. Whether it may go out: `rules/connectors.md` § Prod / live safety.
- The ask, or the verdict on their report, comes first, then only the facts they need, short and in his voice
  (tldr § His voice); a table goes as a picture, since a chat shows no table (tldr § Data table). A sent ask owns its reply (`references/planning-and-tracking.md` § Reply watches).
- Work an agent can do is handed over as one prompt ready to paste, not as a ticket.

## From `rules/copy-quality.md`

For text a person reads (`bin/agent_door.py reader()`): screens, landing pages, emails, errors, docs, README, changelog,
PR and commit texts, drafts he sends, and what a bot or job you build posts. Agent texts, code comments, `CLAUDE.md`,
`AGENTS.md` and `ABOUT.md` are free.

### Nobody takes it for AI-written

- The em dash (—) is the tell readers spot first, so prose goes without it. Use a period, a comma or parentheses; a semicolon or colon in
  its place is the same tell. Number ranges keep the en dash (`$200–$800`).
- Plain words, concrete facts, real numbers, short active sentences, contractions. No hype, filler, bait or fake insight
  ("It's not just X, it's Y"). Judge the sentence, not the word; the words that usually give it away:
  `references/tldr-report-formats.md` § Words that read as AI-written. A project's own ban list wins.
- A rhetorical triple ("No credits. No tiers. No surprises.") is his voice and stays. A filler list of three goes.
- Editing copy for this, change only the tell. Meaning, tone and length are his.

### Say enough, and no more

- The reader can act: lead with the answer, cut what repeats a heading, a label or a point already made, and add what is missing (who, what, when,
  where, why, and the next step). Too short fails like too long.
- A bot's message is understood and acted on from a phone: what happened, what to do, links that carry the ids, evidence one level down
  (`references/tldr-report-formats.md` § Automated message).
