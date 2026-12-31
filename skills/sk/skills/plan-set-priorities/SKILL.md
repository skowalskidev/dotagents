---
name: plan-set-priorities
description: Set the priorities for the work - one ordered list, 1 to n, of everything open (pull requests, Simon's asks, config work, queued jobs), each with its place, what it gives a member, LTV:CAC or revenue per user (measured or a guess), hours left, date and what blocks it. He answers `ok` or moves rows; that order is stored in the config database for every machine and holds until he changes it. Run by the top Orchestrator with his first message of the day or at 09:00, and at once for each new wish. Use for "set the priorities for today", "confirm the priorities for the day", "what are the priorities", "in which order do we work", "order all work by priority", "put the menu second", "move this up", "what do we work on first", or /sk:plan-set-priorities.
argument-hint: "nothing for today's list, or his moves: `menu 2`, `#12 before #34`"
---

# One order for all open work

Simon, 30 Dec 2026: "1st you confirm which are the priorities for the day, and then you work in the order", "if task number one is very
important, then maybe we attack task number one with all resources to get it done and out 1st", "have them all be a-z ie 1-n so that all work
is ordered in the most high priority order". Why: with everything in parallel "at the end of the day we hardly get anything to completion".

The list is the table of open work in the config database. `bin/priorities.py` reads and writes it, and there is no second list: not in a plan,
a file or a chat. Its order is worked out at each reading: a date within a day; then a date within 7 days, or money that waits for this row;
then revenue a week for each hour of work left. His own place beats all of it.

## 1 · Fill it (yours, before he sees anything)

1. Open pull requests, the queue's rows and each piece of plain work that he typed are on it by themselves (`ob <id>`, tied to his message). `priorities.py fill` in
   a folder outside the work repositories takes this machine's queue in at once.
2. Add what is open and stands nowhere else: `priorities.py set "<short name>" --title "<plain words>" --said "<some of his words>"`,
   in a folder of the project it belongs to. `--said` ties the row to his message, which stays whole and unchanged; the title is only our name for
   it. One message with five asks gives five rows. An open step of a plan is a row with `--parent <name>`.
3. `priorities.py` names at its end each row that lacks a fact. Fill every one, or have the lead who owns it do it:
   `priorities.py set <name> --member "<what a member gets>" --usd <revenue a week> --people <a week> --hours <left> --guess "<what it rests on>"`.
   - The number is revenue a week, won or kept from being lost. Over the people who meet it that is revenue per user, and at the same spend it
     moves LTV:CAC alike. `--measured "<source>"` for a number that was read, `--guess` for every other. Really no effect: `--usd 0` with the reason. DON'T invent a lift.
   - `--due` is a date from outside (an event, a promise he gave, a production break: now), never our own estimate.
   - `--after <name>` for what must be done first. A row that holds up money rises by it. For work of the other side (the config repository
     holding up a product's merges), count what it frees as its own money and say so in the guess.
   - A pull request's sentence, wait and time come from its pick (`overview.py pick`), so they are written there.

4. A row you want elsewhere by your own judgement: `priorities.py put "<name>" "<before which one>" --why "<your reason>"`. He reads "the lead put it here" with
   that reason, so DON'T give it a made-up date and don't store it as his order. It moves nothing he placed.

TEST: `priorities.py` ends without "rows lack a fact", and no name in the first ten needs an explanation.

## 2 · Ask him, once

Make the print of `priorities.py` the reply, whole: the first ten in two short lines each, how to answer, the page with all rows. Leave out the part for the lead (it is
gone when step 1 is done). He says `ok` or moves rows. The order runs before and without his answer, and you don't ask again that day.

Store what he said in his own words: `priorities.py order "<his words>"`. Any answer agrees to the list as shown; a move then changes that one
row. Words it can't read: work out which row he means and give it as `<name> <place>` or `<name> before <name>`, then show him the new first ten.

## 3 · A new wish during the day

It stands on the list seconds after he typed it, oldest first among those without a number, on top when he said "this first" (the newest one wins), marked
"not handed out yet". What isn't plain work stands there too, as "waits for its lead", with the yes it needs. In a project the look (`priorities.py judge`) starts what is free to start and writes its verdict on the rest as the row's wait, so you act on that. Before it, or for the config, it starts when you release it:

1. Give it its number, and a short name with `--title` when his words make a poor one (`priorities.py set "<name>" ...`). The answer is its place, so say that line to him ("stands at 3 of 60").
2. Release it: `machine_allocator.py park --state queued --typed <id> --label "<name>"`, and the queue starts it when its place comes. Or a worker has it:
   `obligations.py block <id> "<its step>" --owner <worker>`. It belongs to running work: `--parent <name>`, tell that worker, then close its row
   (`obligations.py close <id> --evidence ... --shows ...`), which takes it off the list.
3. The config's lead gets a line with the ready command after 15 minutes without one of these, a project's lead the look's verdict (or the command, when no look came within two hours), again after a day or when a hand moved it up. A line without a command is yours to judge: it isn't
   plain work (a payment, a message, access, a deletion, a merge, production), it is an idea, a question that may hold work or someone else's words, nobody read it, or his "this first" fits no row or two.

Ask him only when a new row pushes out one he agreed to.

## 4 · Work in this order

- Number 1 gets every machine and worker it can really use, cut into parallel parts. What is left over goes to 2, then to 3.
- A row further down starts when all above it wait for something no machine speeds up, or can't use the room that is free. It is an order: no cap,
  no refusal, no machine idle for it.
- The queue starts by it on every machine, and the leads hand out by it, for the config's own work too.
- It runs day and night without his `ok`. Simon, 31 Dec 2026: "so will you keep working till i come back tomorrow? and not wait for me to approve the
  priorities plan?" A row that needs his merge word is brought to ready, then the next one is taken. Only a merge without his word, money, production and a message to people wait for him.
- `priorities.py set <name> --done "<what shows it>"` when it is live. A pull request ends by itself when GitHub shows it merged or closed.
  A double is closed with `priorities.py join "<double>" "<the row that stays>" --why "<why the same work>"`, never with `--drop`, so his place goes to what stays.

## 5 · Status and evening

A status starts with the first rows of this list: done, in work with a time, blocked by what. In the evening say how many of the rows he agreed to are
finished, and which stands still for what reason.
