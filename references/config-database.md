# The config database: set-up and daily use

One Postgres database per profile holds the shared records: the human's words, decisions, tasks, evidence, messages, trials
and KPI readings. Its tables and rules: `supabase/SCHEMA.md`, generated from `supabase/migrations/`.
The config works without one: every other part runs, and the check prints SKIP for a profile that has none.

## Set up one profile (Mac or Linux, about 10 minutes)

Repeat for each profile (`bin/boundaries.py list`). Each gets a project of its own, under its own Supabase account.

1. Install the two programs. Mac: `brew install libpq supabase`. Debian or Ubuntu:
   `sudo apt install postgresql-client`, and the `.deb` from the
   [Supabase CLI page](https://supabase.com/docs/guides/cli/getting-started). `psql` must be as new as the server or newer
   (`psql --version`), or the backup refuses.
2. Create a free project at [supabase.com/dashboard](https://supabase.com/dashboard). Keep its database password in your
   password manager: Supabase never shows it again.
3. In the project's [Data API settings](https://supabase.com/dashboard/project/_/integrations/data_api/settings) turn off the
   Data API. Nothing here uses it.
4. In [Database settings](https://supabase.com/dashboard/project/_/database/settings) download the SSL certificate.
5. Click **Connect**, choose **Transaction pooler**, and read the host and the user (`postgres.<project>`) from it.
6. Run this in a terminal. It asks for the password at a hidden prompt:

   ```bash
   python3 ~/.agents/bin/config_db_setup.py setup <profile> --host <host> --owner postgres.<project> --ca <certificate file>
   ```

   It runs the SQL files, makes the logins `hook`, `cleanup`, `orchestrator`, `lead` and `worker`, writes this machine's
   connection files and ends with the check. More logins: `--login <name>:<level>`, once per login.
7. Make the first backup, then check again. Every line reads PASS:

   ```bash
   python3 ~/.agents/bin/config_db_setup.py backup && python3 ~/.agents/bin/config_db_setup.py check
   ```

## A second machine

Do step 1, then copy the folder `~/.config/agents/config-db` from the first machine over SSH with its rights (`scp -p -r`) and
run the check. The certificate's path in `pg_service.conf` must exist there too. Copy only the profiles that machine serves.
Running set-up there with `--new-passwords` instead makes new passwords and locks the first machine out.

## Later

| When | Command |
|---|---|
| New SQL files landed, or a login is missing | set-up again with the same words; it changes only what is missing |
| Every day | nothing: the nightly job (`bin/nightly_learning.py`) makes one backup and keeps the newest 7 on this machine; without that job, `config_db_setup.py backup` |
| Something looks wrong | `config_db_setup.py check`; each FAIL names its fix |
| It grows | nothing: after the backup the nightly job moves messages read 30 days ago, and tasks finished 90 days ago that answer no ask, to `archive/` beside the backups. Words, decisions and proofs stay. The check fails from 300 MB on (the [free plan](https://supabase.com/pricing) holds 500 MB) and names the two largest tables |
| A write was kept back or refused | `config_db.py waiting` |
| The project is gone | new project, set-up, load the newest backup with `psql` as the owner before anything is written, set-up again with `--new-passwords` |

Supabase [pauses a free project](https://supabase.com/docs/guides/platform/free-project-pausing) after a week with little
activity, and its own daily backups are for [paid plans](https://supabase.com/docs/guides/platform/backups). The daily backup
covers the second; it lies on the same machine, so copy it to another one as well.

## Bring an existing project's records in

1. `python3 ~/.agents/bin/config_db_move.py run <project folder>`: the human's words, the decisions on them and the open work.
2. For 3 days: write the folder's path into `~/.config/agents/config-db/moving`, and the nightly job runs it; by hand it is the same command, then `config_db_move.py compare <project folder>`. Exit 0 means both sides hold the same.
3. Only then agents read the database alone. The files stay as an archive until a backup was restored once (`config_db_setup.py check`).

## The record files of every machine in the database

`bin/record_sync.py` sends each new line of `.context/decisions.jsonl` and `.context/obligations.jsonl` to the database.
The files stay as the fast copy the programs read; the database holds the whole record, so a lost file comes back. No line goes into
another machine's file: a row names its owner by terminal (`t17`), and that is somebody else there. It runs in the background after each write and at each message of the human.

1. Set-up again on the home machine with the same words (the table `record` is new): the owner's password is typed once.
2. On each machine, write the project folder into `~/.config/agents/config-db/shared`, one a line, then `record_sync.py run <folder>`.
3. `record_sync.py check <folder>`: exit 0 means the same on both sides; it names how many lines stay here because they look like a key. The nightly job does it for every folder in `shared`.

To end it, delete `shared`: the files are complete on every machine. `record_sync.py restore <folder> <empty folder>` proves the way back.
An order of the human keeps its signature, so it counts only on the machine that heard him; others can read it.

## What agents run

`bin/config_db.py --help` has the words. The folder decides the profile. Examples:

```bash
config_db.py do task_claim area=reviews              # the next free task, or no rows
config_db.py do task_finish id=<id> attempt=<n> outcome="built in <commit>"
config_db.py read ask_open
config_db.py add decision context=... choice=... why=... can_undo=true certainty=sure
```

## Machines take work themselves

`bin/config_rooms.py take` reads this machine and this session's login, reports both and takes one task that fits, all in one go.
Nobody sends work to a machine from numbers that are minutes old. `config_rooms.py show` prints the readings alone.

DO name what a task needs when you add it: `config_db.py do task_add title=... needs={macos,claude}`. Words: `macos`, `linux`,
`claude`, `codex` and the capabilities `show` prints, e.g. `docker` or `ios-simulator`.
DO end the claim with `task_finish` or `task_release`; its places are free from then on, also when the lease runs out.
DON'T switch placement over to it yet. The replay of 340 recorded starts (16 to 24 Dec 2026) started 6 of them earlier and
none later: most waited because every machine was full, and no way of handing out work changes that. On 24 and 25 Dec a machine
had room in 1,139 readings while work that could start was waiting; those starts are not in the record, so only 3 days side by
side can show the gain.
TEST for the switch: in those days no idle machine beside waiting work it may do, no refusal that proves wrong, no reading over
10 minutes used, no lead moved.

## What protects what

- The database refuses: another login's claim, a late result, an edit of words or decisions, a merge without a pass on that
  commit, a lower level replacing a higher one's decision.
- The logins tell agents apart so that mistakes are caught. They are no wall between agents of one machine: those share a
  user account and could read each other's password from `pgpass`.
- The owner's password is on no machine. Only a human typing it can change tables.
