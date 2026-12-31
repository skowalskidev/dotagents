# The config database: set-up and daily use

One Postgres database per profile holds the shared records: the human's words, decisions, tasks, evidence, messages, trials
and KPI readings. Its tables and rules: `supabase/SCHEMA.md`, generated from `supabase/migrations/`.
The config works without one: every other part runs, and the check prints SKIP for a profile that has none.

Supabase is the one database of a profile, shared by all its machines. DON'T run a Postgres on a machine to hold records or to copy them.
Simon, 27 Dec 2026: "It's gonna be a nightmare to keep backups in sync for the local postgress", and it would "use up compute resources
and memory storage"; "I'd be wary of anything that you do that is a duplicate of anything else"; "maybe we just depend on super base".
So the records live in the database alone, with no copy on a machine. While it is away a reader says so and goes on; a new entry waits in
this machine's list of unsent entries, its only place until it is sent. Messages between agents wait in a list of their own, so they never
stand before a task or a decision; the hourly check of each machine empties both lists of every profile set up there, outside minutes 20 to 35.
A Postgres in a test is thrown away with it.
A read buffer of the lines read so far lies beside that list, because the free plan moves 5 GB a month and one list is up to 0.9 MB. It is
no record: when it does not fit it is thrown away and read again, and nothing repairs, saves or compares it.
DON'T make a backup of the database here. Simon, 27 Dec 2026: "It's completely redundant to pull a backup of the database", and "don't leave
legacy code". What he was told that day: the free plan keeps [no backups](https://supabase.com/docs/guides/platform/backups), so a row
deleted by mistake stays gone.
TEST: no machine of the fleet has a running Postgres that a config program started outside a test.

## What the free plan counts, and when Supabase refuses

Supabase counts [5 GB of traffic a month](https://supabase.com/docs/guides/platform/manage-your-usage/egress) for the organization, the
pooler's too. Its month starts on the day the organization was made; the dashboard names the end under "Upcoming Invoice".
- Every answer is one line, `bytes time asker`, in `state/config-db/<profile>/traffic/<month>`. A connection costs 4.3 kB more, measured on 31 Dec
  2026 (3.5 kB are the server's certificates), and a further question in an open one 90 bytes; its asker then stands behind a `~`.
  Each machine reports what its month reaches once a day, as `kpi_reading` `traffic.<machine>`.
- Most of it is connections, not rows, so what belongs together shares one: `config_db.query` takes a list of statements. Lines go out and are
  read back in one, a pass over the items reads all four lists in one and sends in a second, and ten kept writes go together. A program
  that asks more than once does it inside `config_db.one_line()`.
- What all programs of a machine ask again and again (new messages, the item lists, the one list) one of them asks for all, every 15 s in
  connections that stay open: `bin/config_db_line.py`, a thread of a program that lives on anyway, the first one by a lock. On the home
  machine that is the fleet watch, on the others a chat's launcher. The others read the copies it leaves, none older than 20 s, and the
  list never one from before a write of this machine. With the line hung, cut or gone each asks for itself, so no old hold passes for a
  current one. Start no program for it. Codex's launcher hands over to Codex and is gone, so a machine with Codex workers alone has no such
  program.
- A pass over the item lists reads and judges only what somebody wrote: `<list>.clean` beside its notes holds the time and size of the list's
  files, how far the database went and the fingerprints of the rows that stay on this machine. A row that may go to a database is judged
  each time. After an hour, or when the code or the names that judge changed, all of a list is read and judged again.
- A read brings what is new: a row of an item that this machine holds at the same revision comes without its body.
- A list that is asked for often and seldom changes comes through `if_changed` in `bin/config_db.py`: the database makes it at each call and
  sends only the rows whose fingerprint this machine's copy does not have, and the order, much as
  [HTTP does with ETag and If-None-Match](https://www.rfc-editor.org/rfc/rfc9110.html#section-13.1.2) for a whole answer. A fingerprint of
  the whole list comes along each time; when the list put together here has another, all of it is read. A number that shifts in every row
  when one is added stands beside the rows, not in them (`READ` in `bin/priorities.py`).
- A whole reading (the nightly comparison, a lost read buffer) starts from a copy of the last one, and the database vouches for it by a count and
  a digest of the lines it holds now; what differs is read whole.
- The comparison of files and database sends the bodies up and lets the database compare them, so a copy is never compared with a copy.
- Over the month's limit Supabase may [answer 402, make the database read-only or pause the project](https://supabase.com/docs/guides/platform/billing-faq)
  until the next month starts. The config then works as with a database that is away: work goes on from the local files, writes wait and
  none is marked refused, a merge goes by the files, and the check names the cause in one line. A paid plan needs the human's yes.
- A database that has not answered for a day, whatever the reason, is one finding of the hourly checks.

## Set up one profile: one sign-in, once (Mac or Linux, about 5 minutes)

Repeat for each profile (`bin/boundaries.py list`).

1. Install the two programs. Mac: `brew install libpq supabase`. Debian or Ubuntu:
   `sudo apt install postgresql-client`, and the `.deb` from the
   [Supabase CLI page](https://supabase.com/docs/guides/cli/getting-started). `psql` must be as new as the server or newer
   (`psql --version`).
2. Run this in a terminal and sign in on the browser page that opens, with the Supabase account of that profile:

   ```bash
   python3 ~/.agents/bin/config_db_setup.py setup <profile>
   ```

The rest goes by itself. It finds the config project of the account or makes one, on the free plan only, in an organization of its
own ("Ann's Acme dotagents"), so it never stands among a company's tools. It runs the SQL files, makes the logins `hook`,
`cleanup`, `orchestrator`, `lead` and `worker`, writes this machine's connection files, puts the
connection into the project's Vault and ends with the check. Every line reads PASS or SKIP; only "the key opens this project
alone" fails while the account holds other projects (below).

Any other Postgres works too: `setup <profile> --host <host> --owner <user> --ca <certificate file>` asks for the password once.

## A new or second machine

Clone the repo, run `bash ~/.agents/dotfiles/bootstrap.sh --shell`, fill in or copy over `identity.local.json`, then the same command as above.
The sign-in finds the project, and its Vault gives back the connection, so no other machine is locked out.
No browser there: copy the one file `~/.config/agents/config-db/<profile>.key` over SSH with its rights (`scp -p`), then run it.
A token for this project alone (below) can't look the project up: add `--project <id>`, the part after `/project/` in its dashboard address.

## A key for this project alone

The browser sign-in gives a key that opens every project of the account ([Supabase](https://supabase.com/docs/guides/platform/personal-access-tokens):
"your account's full access"). `check` fails while the account holds other projects. The human's one step for it:

1. Open [the access tokens](https://supabase.com/dashboard/account/tokens) of that account and make a new token for the config's project
   (`dotagents-<profile>`) alone. Read and write: Project settings, Database, Database config. Read only: Connection pooling, and
   Organization members where the form offers it (else look there yourself now and then: nobody but you belongs in it).
2. `python3 ~/.agents/bin/config_db_setup.py key <profile>`, and paste it at the hidden prompt. A token that opens more is refused,
   and the old key stays. The same on each other machine that holds a key.
3. Delete the old tokens there: those the sign-in made are named `dotagents-<machine>`.

## Logins of its own for each machine

1. `config_db_setup.py own-logins <profile> mac` on the machine that holds the owner's password; `own-logins <profile> <name> --on <ssh name>` for each other one.
   The passwords go there through ssh. A machine's new logins replace the shared ones on it at once.
   A machine that somebody else administers, or whose disk is not encrypted, gets `--only worker`: messages and tasks go straight to the database, and what
   the other logins do stays with the human's own machine. That is the step the human says yes to in the machine's `machine_onboard.py signin` or in `dotfiles/set-up-once.py`; an agent does not run it.
2. When each machine has its own: `config_db_setup.py retire-shared <profile>`.

A row then says which machine wrote it, and `config.agent_retire('worker_<name>')` and its siblings lock out one lost machine alone.
No variable picks `hook` or `cleanup`: only the program that reads the human's words, the record programs and the nightly clean-up use them.

## A database of its own for one agent

For an agent that runs away from these machines (a scheduled job on GitHub, say) and reads text of strangers: its key opens one schema of a
project of its own, never the config database. The human pastes one line and signs in once in the browser:

```
python3 ~/.agents/bin/config_db_instance.py make <profile> --agent <project>:<name>:<owner/repo>:<environment>:<SECRET_NAME>
```

- An empty project of that name in that organization is taken over; a paused one, a paid plan, or
  tables, people, files, secrets, jobs or Edge Functions in it stop the run before any change.
- Somebody else can own that organization, so its projects take none of the human's own two places: they make both projects first, and only then
  invite the human as Administrator (Supabase counts the places of every Owner and Administrator when a project is made). The line takes them
  over without a password being passed on. Afterwards the human goes down to Developer.
- Several agents: `--agent` once for each, one sign-in for all. Without the part after `<name>` nobody gets the key yet.
- It shows the account and what it holds, and makes the free project in the one organization of the agents (`<Label> agents`, made with the first),
  apart from the config's own, whose 5 GB of traffic it so never touches. The agents share the 5 GB of theirs. In it: the schema `<name>`
  and the login `<name>_agent`. The address goes straight into the GitHub environment. The key of the sign-in is gone when the run ends.
- One person has [two active free projects](https://supabase.com/docs/guides/platform/billing-on-supabase) over all organizations where they are
  Owner or Administrator. With both in use, or signed in with an address that is not in the
  profile's `emails`, it stops before it makes anything; sign in with another address of the profile then.
  With one place left it makes the first agent's and names the other.
- The agent's tables: `config_db_instance.py apply <profile> <project> < tables.sql`. What is made in the schema is open to the login by itself.
- A new password, or a lost secret: the first line again. No sign-in for an agent it finished: the owner's password lies in `<profile>-<project>.instance` beside the others.
- The nightly job asks each one a small question, because Supabase pauses a free project after a week without use.
- The address is the shared pooler in transaction mode: IPv4, no prepared statements. The client needs Supabase's
  [public certificate](https://supabase.com/docs/guides/database/psql) for `sslmode=verify-full`.

## Agents change it without a human

- The account's key and the owner's password stay on the machine (mode 600), by the human's order of 26 Dec 2026: "it shouldn't give
  itself limited roles in a way that it's not going to be able to self-improve". So an agent asks for no password, ever.
- A new table or function: a new numbered file in `supabase/migrations/`. After it lands the home machine runs it
  by itself, and the nightly job does what was missed. A change past those files is a fault that the check names.
- Anything else: `config_db_setup.py sql <profile>` runs SQL as the owner, `config_db_setup.py api <profile> <METHOD> <path>` calls the
  [Management API](https://supabase.com/docs/reference/api/introduction) on
  the config's own project, for the calls that show no key, cost nothing and end nothing (the list `OPEN` in that file). A paid plan, an add-on
  or deleting a project still needs the human's yes (`rules/spend-approval.md`), in the dashboard.
- A project's folder opens the database of its own profile only; the config repository serves every profile.
- A free project that was paused wakes up in the nightly job.

## Where secrets live

In private files on the machine that uses them: mode 600, outside every repository, on an encrypted disk (FileVault, LUKS). Nothing copies
them: a lost key is made again at its owner (`auth.steps`, README § Secrets to recreate). Simon, 26 Dec 2026: "I don't think we need a
backup for the freaking secrets". Read that day, what the owners tell developers:

| Source | Development secrets |
|---|---|
| [Next.js](https://nextjs.org/docs/app/guides/environment-variables) | `.env` files, all in `.gitignore` |
| [Vercel](https://vercel.com/docs/environment-variables) | its own store, `vercel env pull` writes `.env.local` |
| [Supabase](https://supabase.com/docs/guides/functions/secrets) | a `.env` file in `.gitignore` |
| [OpenAI](https://help.openai.com/en/articles/5112595-best-practices-for-api-key-safety) | an environment variable |
| [Stripe](https://docs.stripe.com/keys-best-practices) | the platform's secrets store, without one an environment variable |
| [GitHub](https://docs.github.com/en/rest/authentication/keeping-your-api-credentials-secure) | a secret manager |
| [Firebase](https://firebase.google.com/docs/functions/config-env) | Cloud Secret Manager |
| [1Password](https://developer.1password.com/docs/cli/secrets-environment-variables) | references in `.env`, filled in at the start |

None of the eight names the macOS Keychain for them; it holds the logins that tools make for themselves (Claude Code, `gh`). A project's
production keys stay in that project's own store. The one entry in this database's Vault is its own connection.

## Later

| When | Command |
|---|---|
| New SQL files landed | nothing: each fast-forward of the home machine's checkout runs them, a landing's too; by hand `config_db_setup.py update` |
| SQL files on a branch, or not committed | nothing: only a checkout whose commit is in `origin/main`, with no loose file under `supabase/migrations`, runs them |
| A login is missing | set-up again; it changes only what is missing |
| Something looks wrong | `config_db_setup.py check`; each FAIL names its fix |
| It grows | nothing: the nightly job moves messages 30 days after they were sent, and tasks finished 90 days ago that answer no ask, to `archive/` beside the unsent list. Words, decisions, proofs and the lines of the record files stay for good: about 800 lines in the first month, far under 1 MB. The check fails from 300 MB on (the [free plan](https://supabase.com/pricing) holds 500 MB) and names the two largest tables |
| It is read too often | the check says what the month reaches and the three askers that read the most in the last day, and fails over 1.3 GB for this machine alone or 4 GB for all machines that reported (the free plan gives 5 GB to all) |
| Clocks | the check fails when this machine's clock is over 5 s off: the record files are put in order by it |
| A write was kept back or refused | `config_db.py waiting`; `config_db.py drain` sends what waits, for every profile here. The check fails when one has waited over 2 hours |
| The project is gone | `config_db_setup.py setup <profile>`: a new, empty project |
| The key no longer works | delete `<profile>.key` in `~/.config/agents/config-db`, then set-up again: one sign-in |

Supabase [pauses a free project](https://supabase.com/docs/guides/platform/free-project-pausing) after a week with little
activity; the nightly job is activity enough.

## Bring an existing project's records in

1. `python3 ~/.agents/bin/record_sync.py on <project folder>`, on each machine. It stays on only when both sides are the same.
2. `record_sync.py compare <project folder>` says it again at any time, and the nightly job each night. Exit 0 means the same.
3. `record_sync.py clear <project folder>` then deletes the old files, after each line of them was found in the database.

## The record files of every machine in the database

`bin/record_sync.py` keeps the decisions and the open work of a project in the database, for all machines. `.context/decisions.jsonl` and
`.context/obligations.jsonl` hold only what did not go out yet: a line leaves them once it can be read from the database. That runs in the
background after each write and at each message of the human, for a worker only where no run came for ten minutes, and once an hour on every
machine. Every program reads through `load()` or `lines()` and writes through `save()`
in that file; `bin/record_sync.test.py` fails when a program opens a record file by itself.

- A chat in a git worktree writes to that worktree's own `.context/obligations.jsonl`. The run of the main folder sends those lines too and
  leaves the file. Orders in a worktree's `decisions.jsonl` stay there, and so do the rows a program wrote while a branch was tried. Before a
  clean-up removes a worktree, `record_sync.py run <worktree>` sends what is left; exit 1 keeps it.

- A close written on one machine closes the row on every other one. `obligations.py open --all` lists the rows of all.
- `t17` of another machine reads `t17@<machine>`. Alerts, daily lists and hand-overs leave its rows to that machine. `block <id> "<next>" --owner t3@<machine>` hands a row over.
- Age: a command an agent types waits for the newest lines, at most 1 s. A hook reads what is there, at most 5 minutes old, and starts the
  next call in the background. After a longer pause it waits for that one call too.
- Database away: nobody waits, stderr and the next prompt say since when the reading is old, and new lines go out when it is back.

1. On each machine: `record_sync.py on <folder>`. It writes the folder into `~/.config/agents/config-db/shared`, sends every line, the archived ones too, and compares each open row by its id. When one is not the same on both sides, it switches off again and the files stay as they were.
2. `record_sync.py check <folder>`: exit 0 means nothing waits here; it names how many lines stay because they look like a key. The nightly job does it for every folder in `shared`.
3. `record_sync.py clear <folder>`: looks up every line of the old files and archives in the database, then deletes them. One line that is missing there stops it before anything goes.

Another project of the profile needs only these steps. A folder that is not in `shared` works from its own files, as before.

The way back is `record_sync.py off <folder>`: the files of the machine then hold the lines it wrote that still count. What others closed is not in them, and the whole history stays in the database.
An order of the human keeps its signature, so it counts only on the machine that heard him; others can read it (`decision_ledger.py list`).

## The receipts of a merge

What was checked on which commit, and what was left open on purpose, is the third store of a project, `receipts`. `bin/merge_record.py` alone writes and judges it.

1. On each machine: `record_sync.py on <folder>`, also for a folder that is on. It copies this machine's lines from `state/landing-gates.jsonl` and prints how many were there before and after. A second run copies nothing twice. Its exit code speaks of the decisions and the open work; for the receipts it is the next line. A database that says it does not take them yet needs `config_db_setup.py update` first.
2. `merge_record.py send --dry-run <folder>`: exit 0 means every line that may leave is there. The nightly job sends what is missing.

- Every line stays in the file, so the daily count judges the files of this machine and of each machine that answers exactly as it does without a database.
- Only when all of that lets the merge through, a program of its own asks the database, for 3 s at most. A FAIL there holds the merge. A PASS there carries none: the machine may hold a newer FAIL that never went out.
- Of another machine only a PASS or a FAIL counts, never a waiver. That goes for a second machine of the same name too, and a FAIL counts from a machine at rest.
- A hold that stands on the database alone ends with a newer result recorded on the merging machine: the landing gate for its rows, `intent-ledger.sh gate` for a stage or tier row. The text names the one it needs.
- A repository whose folder is not shared on the merging machine is judged by the files alone.
- A result under another name than the folder's git origin (a renamed repository) is not sent; `record_sync.py on` names it.
- A check starts the sending in the background and waits for nothing. What does not arrive goes out with the next check or in the night, and the nightly log names how many are missing.
- Database away, or no login here: the merge names the database that gave no answer and goes by the files.
- A line that was cut off, looks like a key, names other work or names no repository stays in the file alone and is counted aloud.

## The queue, promised results, ask lists and notes

These change in place, so each item is one row of `config.item` with a revision ([optimistic concurrency](https://learn.microsoft.com/en-us/sql/odbc/reference/develop-app/optimistic-concurrency)).
`bin/item_sync.py` carries changes both ways: all four in the background after each write of the
queue or a promised result, once an hour on every machine (a worker's writes start none), and each night.

1. `item_sync.py sort`: how many items belong to which profile. It writes and sends nothing.
2. `item_sync.py on <profile>`: sends, fetches and checks; it switches off again when one item is not the same.
3. `item_sync.py check <profile>`: exit 0 means the same on both sides. The way back is `item_sync.py off <profile>`: the files hold every item.
More than 20 items and over half of a file gone at once stops a pass and marks nothing; `on` again takes the file as it is. A lost file gets every item back.

- Which profile: the folder of an item says it, and a name of another profile (repository, address, cloud project, ticket, pull request, a name in `privateNames`)
  takes that back. Such an item stays in its file and is counted. `record_sync.py` asks the same sorter before it sends a line.
- A folder that lies on another machine is judged by the git origin its queue row was placed with, and by the same folder below this
  machine's home where that is a checkout (not a link). No recorded origin, two answers that differ or a path with `..` leave the item
  in its file. A launch records the origin and `machine_allocator.py park` reads it on the folder's machine (the homes each audit reads).
- Two changes of one item: the later writer gets the newer row back and merges field by field; for one field the machine that works on the item wins.
  The older version stays in `config.item_was` for 30 days, then the nightly clean-up archives it. A promise keeps only its newest one.
- Another machine's item: `item_sync.py show <profile> <store>`, then `change <profile> <id> field=value`. Its machine takes the change over at its next pass.
- A note is a `.context/*.md` of a shared folder, or a page under `~/.local/state/agents/` in `worker-reports`, `resume-notes` or `briefs`.
  Such a page has no folder, so it goes by what it names (a work repository, its organization, its ticket numbers); one that names none stays in its file.
  What a worker on another machine wrote: `item_sync.py show <profile> note`.
- What stays on its machine because it means nothing on another: port lanes and heavy-step leases, the timed checks of a chat, the checkpoint of a
  usage limit, the record that a session was learned from (the nightly run fetches those). Which work runs where is in the database: `task`, `turn`, `room`.
- The notes of a work repository go to the database of the work profile, never to another one. Its key and secret filter is the same as for every item.

## The open pull requests and what was said about them

Two raw tables, one read. `config.pr` holds what GitHub said, one row each, overwritten by a newer reading (`pr_put`). `config.fact` holds what
people and agents said or did, one row when it happens, never changed: `said` (what he typed), `replied` (the answer he got), `asked`, `pick`
(a lead's recommendation for one commit), `about` (ties a message to a pull request he did not number), `work`. No row says open, late or
waiting: `bin/overview.py` works that out each time from `config.overview(<owner/name>)`.

- `said` and `replied` go in through the login `hook` alone; the row rules refuse them from an agent's login.
- The queue's own GitHub read writes `config.pr` in the background after each good one. A pull request that left the list is read once more.
  For one that changes a screen, `data.screens` holds the screen files, the pictures and video in its text, the commits named beside them and the
  newest commit that changed a screen. The reader derives `old`; it is no guard, and an order of his stands without new pictures.
- A message that looks like it holds a key, or names another profile's work, stays on its machine: the row says so instead.
- `bin/overview_fill.py` moves what stood in the chats, once on each machine, and can run again: every fact has the same id each time.
- `bin/overview_live.py` writes `said` and `replied` from then on: each message of his starts it apart from his prompt, and so does the end of each turn.
  It reads the chat's own file, waits here while the database is away, and starts again from the saved prompt when it was ended.

## The one list of open work

`config.task` holds one row for each open item, with raw facts: his message by link (`said`, a `config.fact` that never changes), our title, what a
member gets, revenue a week with `worth` measured or guess and its source, people a week, hours left, `due`, `blocked_by`, `parent`, and `place`, his own.
The view `config.task_ranked` works out the order each time it is read, so no number 1 to n is stored and none gets old.

- `bin/priorities.py` writes through `task_set` and `task_place` and prints the list; `/sk:plan-set-priorities` says when and how.
- A pull request's row opens and ends by itself: a trigger on `config.pr` does it at the reading that shows the change, on whichever machine that ran.
- What he types comes in by itself: `bin/ask_audit.py typed` splits his message, `priorities.enlist` writes a row for each piece of plain work and ends it with its
  obligation. The clock that reads his chats every five minutes brings what didn't get through and the queue's rows, starts what is free to start in a project (`priorities.judge`) and tells the lead what nobody has (`priorities.remind`).
- A program asks `priorities.ranks()` for `{project: {ref: n}}`; the queue does so at each start.
- A lead's own decision is `priorities.py put <name> <before which> --why "<reason>"`: shown as the lead's, beside its neighbour wherever that goes, beaten by any place of his.
- A pull request no program here reads (a teammate's) ends by `priorities.pulls`, which asks GitHub every ten minutes on the same clock.
- The line of a pull request says how many of his messages still wait under it: `obligations.still_open` reads "Carried by PR #N" in an ask's next step, and
  the pass that reads the asks leaves the numbers in a file on this machine, so the list asks the database for nothing more.
- Without a place of his a row stands before the first one he agreed to that the facts put behind it. A row he moved by hand draws none along.
- Rows of the areas `start` and `moved` are no work and never show. `config-repair` rows are the config's own faults and stand after all with an effect.

## What the config writes about itself

`bin/config_feed.py` keeps each of these for the next sender, so nobody waits:

| Table | What | When |
|---|---|---|
| `evidence` | the suite's result on each landed commit | after each landing |
| `kpi_reading` | the ten KPIs of the last two recorded days; the count of each hourly check | each night; when a count changes |
| `message` | who told whom what, up to 2,000 characters, for a profile that is on in `items`; one that names another profile's work stays out. A row without a `role` is a copy: Herdr itself delivers the message, so `read_at` stays empty except for one taken with `message_take`, and no program reads it back. A row with a `role` is the message itself (`references/parallelization.md` § Agent roles) | a copy: kept with each `hc send`, sent by the hourly check; one to a role: at once, read once at the mark of its sender's terminal, so nobody asks the database in a loop |
| `trial` | one running trial of the config | `bin/config_repair.py` |

`config_feed.py week` sets yesterday's ten beside the seven days before.

## What agents run

`bin/config_db.py --help` has the words. The folder decides the profile. Examples:

```bash
config_db.py do task_claim area=reviews              # the next free task, or no rows
config_db.py do task_finish id=<id> attempt=<n> outcome="built in <commit>"
config_db.py add decision context=... choice=... why=... can_undo=true certainty=sure
```

`read task_open`, `ask_open` and `decision_now` show the rows of those tables alone. The open work and the decisions of a project stand in
its record files, which `obligations.py open --all` and `decision_ledger.py list` show.
The tasks of the area `moved` are copies of 26 Dec 2026 whose real rows are in the open work. A claim that names no area passes them over.
`config_db_setup.py close-area <profile> moved --moved-at <when the copies were made, with zone> --dry-run` counts them and names, on screen
alone, each row it would leave; the same without `--dry-run` ends the rest as `dropped`. A row under a live claim, made after that time or
with no line in the open work stays, and a time in the future is refused. Old rows of `decision` and `ask` beside them
stay as they are: those tables only grow.

## Machines take work themselves

`bin/config_rooms.py take` reads this machine and this session's login, reports both and takes one task that fits, all in one go.
Nobody sends work to a machine from numbers that are minutes old. `config_rooms.py show` prints the readings alone.

DO name what a task needs when you add it: `config_db.py do task_add title=... needs={macos,claude}`. Words: `macos`, `linux`,
`claude`, `codex` and the capabilities `show` prints, e.g. `docker` or `ios-simulator`.
DO end the claim with `task_finish` or `task_release`; its places are free from then on, also when the lease runs out.
`config_rooms.py on <profile>` lets the work queue take a place in the database before each start, and ask the machine a last time;
`off <profile>` is the way back. Off until somebody switches it on, per profile.
WHY a pull: the replay of 340 recorded starts (16 to 24 Dec 2026) started 6 of them earlier and none later. Most waited because every
machine was full. In the 14 days to 27 Dec the queue asked 42,197 times for 973 jobs, up to 655 times for one, and 98% of the answers
were "no place" (written once per reason since 24 Dec: 11,197 lines a day before, 1 after). A machine that takes work when it has room asks for none of these. On 24 and 25 Dec a machine had room in 1,139 readings
while work that could start was waiting.
TEST for the switch: in those days no idle machine beside waiting work it may do, no refusal that proves wrong, no reading over
10 minutes used, no lead moved.

## What protects what

- The database refuses: another login's claim, a late result, an edit of words or decisions, a merge without a pass on that
  commit, a lower level replacing a higher one's decision.
- The logins tell agents apart so that mistakes are caught. They are no wall between agents of one machine: those share a
  user account and could read each other's password from `pgpass`.
- The owner's password and the account's key lie on the machine for the agents to use, so whoever can read this user's files can
  change or read all of it. The check fails when anybody else is a member of its organization.
