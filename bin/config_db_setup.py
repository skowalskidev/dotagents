#!/usr/bin/env python3
"""Set up, check and back up the config database of a profile. Guide: references/config-database.md

  config_db_setup.py setup <profile> --host H --owner U [--port 6543] [--db postgres] [--ca FILE]
                     [--login name:level ...] [--new-passwords]
        asks for the owner's password at a hidden prompt, runs the numbered SQL files, makes the logins and writes this
        machine's connection files. Safe to run again; that is also how new SQL files and new logins get there.
  config_db_setup.py check [profile ...]     one line per part: PASS, FAIL with what to do, or SKIP with the reason
  config_db_setup.py backup [profile ...]    a dump of the rows into ~/.local/state/agents/config-db/<profile>/backup

Levels for --login: worker, lead, orchestrator, human (the hook that writes the human's words), cleanup.
The owner's password goes to the two programs that need it through their environment. It is never written down, shown or
put on a command line. The agents' passwords are made here, stored in pgpass (mode 600) and never shown; the database
gets only their SCRAM verifier.
"""
# mainstream: Supabase CLI `db push` + psql + pg_dump, https://supabase.com/docs/guides/deployment/database-migrations
import argparse
import base64
import configparser
import contextlib
import getpass
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import boundaries  # noqa: E402
import config_db as db  # noqa: E402
import config_home  # noqa: E402
import config_schema as cs  # noqa: E402
import orchestrator_log  # noqa: E402

LOGINS = ["hook:human", "cleanup:cleanup", "orchestrator:orchestrator", "lead:lead", "worker:worker"]
GROUPS = {"worker": "config_agent", "lead": "config_agent", "orchestrator": "config_agent",
          "human": "config_hook", "cleanup": "config_cleanup"}
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
USER = re.compile(r"[a-z][a-z0-9_]*(\.[a-z0-9]+)?")
LOCAL = {"localhost", "127.0.0.1"}
BACKUPS_KEPT, BACKUP_FRESH_S = 7, 26 * 3600
SIZE_ALARM = 300_000_000  # bytes, of the 500 MB of the free plan
TIDY_ROWS = 500


class Stop(Exception):
    pass


def session_port(port):
    """Supabase's shared pooler: 6543 lends a connection per transaction, 5432 for a whole session, as files and dumps need."""
    return 5432 if int(port) == 6543 else int(port)


def full_name(login, like):
    return login + like[like.index("."):] if "." in like else login


def scram(password):
    """What Postgres itself would store, so the password is not in the statement or the server's log."""
    salt, rounds = secrets.token_bytes(16), 4096
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    stored = hashlib.sha256(hmac.new(salted, b"Client Key", "sha256").digest()).digest()
    server = hmac.new(salted, b"Server Key", "sha256").digest()
    text = lambda raw: base64.b64encode(raw).decode()
    return f"SCRAM-SHA-256${rounds}:{text(salt)}${text(stored)}:{text(server)}"


def ask_password(owner):
    if not sys.stdin.isatty():
        raise Stop("run this in a terminal: the password is typed at a hidden prompt")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)  # no hidden prompt, no password
        try:
            return getpass.getpass(f"Password of {owner} (hidden): ")
        except getpass.GetPassWarning:
            raise Stop("this terminal cannot hide the password")


# --- this machine's connection files ---------------------------------------------------------------------------------

def services():
    parser = configparser.ConfigParser(interpolation=None)
    with contextlib.suppress(OSError):
        parser.read_string((db.files() / "pg_service.conf").read_text(encoding="utf-8"))
    return parser


def pass_lines():
    try:
        return (db.files() / "pgpass").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def names_here(host, database):
    """The users of one database this machine has a password for."""
    rows = [line.split(":") for line in pass_lines() if line and line[0] != "#"]
    return [r[3] for r in rows if len(r) >= 5 and r[0] == host and r[2] == database]


def write_files(profile, section, passwords):
    home = db.files()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    home.chmod(0o700)
    parser = services()
    parser[profile] = section
    text = io.StringIO()
    parser.write(text, space_around_delimiters=False)
    atomic_file.write_text(home / "pg_service.conf", text.getvalue(), mode=0o600)
    start = {f"{section['host']}:*:{section['dbname']}:{user}:" for user in passwords}
    lines = [line for line in pass_lines() if not any(line.startswith(s) for s in start)]
    lines += [f"{section['host']}:*:{section['dbname']}:{user}:{word}" for user, word in passwords.items()]
    atomic_file.write_text(home / "pgpass", "".join(line + "\n" for line in lines), mode=0o600)


# --- set-up -----------------------------------------------------------------------------------------------------------

def clean_env(**extra):
    return {**{k: v for k, v in os.environ.items() if not k.startswith("PG")}, "PGCONNECT_TIMEOUT": "10", **extra}


def as_owner(section, owner, password, sql):
    ssl = "".join(f" {k}='{section[k]}'" for k in ("sslmode", "sslrootcert") if k in section)
    where = f"host={section['host']} port={session_port(section['port'])} dbname={section['dbname']} user={owner}{ssl}"
    done = subprocess.run([db.psql_path(), "-X", "-q", "-A", "-t", "-w", "-v", "ON_ERROR_STOP=1", "-f", "-", where], input=sql,
                          env=clean_env(PGPASSWORD=password), capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise Stop("the database said: " + " ".join(done.stderr.split())[-400:])
    return done.stdout.strip()


def run_files(section, owner, password):
    """`supabase db push`: runs the files this database has not had yet and remembers them."""
    tool = os.environ.get("CONFIG_DB_SUPABASE") or shutil.which("supabase")
    if not tool:
        raise Stop("the Supabase CLI is not installed (https://supabase.com/docs/guides/cli/getting-started)")
    query = {k: section[k] for k in ("sslmode", "sslrootcert") if k in section}
    url = (f"postgresql://{urllib.parse.quote(owner)}@{section['host']}:{session_port(section['port'])}/{section['dbname']}"
           f"?{urllib.parse.urlencode(query)}")
    with tempfile.TemporaryDirectory() as tmp:  # the CLI leaves working files beside supabase/
        shutil.copytree(cs.ROOT / cs.FILES, Path(tmp) / cs.FILES)
        done = subprocess.run([tool, "db", "push", "--db-url", url, "--yes"], cwd=tmp, capture_output=True, text=True,
                              env=clean_env(PGPASSWORD=password, DO_NOT_TRACK="1"), timeout=180)
    if done.returncode:
        raise Stop("the SQL files did not run: " + " ".join((done.stderr + done.stdout).split())[-500:])


def wanted_logins(rows):
    out = {}
    for row in rows:
        login, _, level = row.partition(":")
        if not db.NAME.fullmatch(login) or level not in GROUPS:
            raise Stop(f"--login {row}: write name:level, level one of {', '.join(GROUPS)}")
        out[login] = level
    return out


def setup(args):
    if args.profile not in boundaries.profiles():
        raise Stop(f"no profile {args.profile} (bin/boundaries.py list)")
    if not (HOST.fullmatch(args.host) and USER.fullmatch(args.owner) and db.NAME.fullmatch(args.db)):
        raise Stop("--host, --owner or --db holds a character no database address has")
    wanted = wanted_logins(args.login or LOGINS)
    section = {"host": args.host, "port": str(args.port), "dbname": args.db}
    if args.ca:
        ca = Path(args.ca).expanduser().resolve()
        if not ca.is_file() or "'" in str(ca):
            raise Stop(f"--ca: no file {ca}")
        section.update(sslmode="verify-full", sslrootcert=str(ca))
    else:
        section["sslmode"] = "disable" if args.host in LOCAL else "require"
    db.psql_path()
    password = ask_password(args.owner)
    as_owner(section, args.owner, password, "select 1")
    run_files(section, args.owner, password)
    there = set(as_owner(section, args.owner, password, "select login from config.agent where retired_at is null").splitlines())
    fresh = {n for n in wanted if n not in there}
    make = "".join(f"select config.agent_add('{n}', '{GROUPS[wanted[n]]}', '{'worker' if wanted[n] == 'cleanup' else wanted[n]}');"
                   for n in sorted(fresh))
    fresh |= set(as_owner(section, args.owner, password, make + "select config.agent_logins()").split())
    here = set(names_here(args.host, args.db))
    passwords, elsewhere = {}, []
    for login in sorted(set(wanted) | fresh):
        user = full_name(login, args.owner)
        if login in fresh or args.new_passwords:
            passwords[user] = secrets.token_urlsafe(32)
        elif user not in here:
            elsewhere.append(login)
    if passwords:
        as_owner(section, args.owner, password, "".join(
            f"alter role {user.split('.')[0]} password '{scram(word)}';" for user, word in passwords.items()))
    old = services()
    first = next((n for n, level in wanted.items() if level == "worker"), next(iter(wanted)))
    section["user"] = old[args.profile]["user"] if args.profile in old else full_name(first, args.owner)
    write_files(args.profile, section, passwords)
    print(f"config-db: {args.profile} is set up; new passwords for: {', '.join(p.split('.')[0] for p in passwords) or 'none'}")
    if elsewhere:
        print(f"config-db: {', '.join(elsewhere)} already had a password on another machine. Copy pgpass from there, or run "
              "this again with --new-passwords, which locks the other machine out until it gets the new file.")
    if config_home.is_home()[0] and not backups(args.profile):  # or the check below fails on a set-up that went well, and it is run again
        try:
            backup(args.profile)
        except (Stop, db.Away, db.Refused, ValueError, KeyError) as why:
            print(f"config-db: no first backup: {why}")
    return check([args.profile])


# --- check ------------------------------------------------------------------------------------------------------------

class Skip(Exception):
    pass


def expect(ok, why):
    if not ok:
        raise Stop(why)


def everyone(profile):
    section = services()[profile]
    return section, names_here(section["host"], section["dbname"])


def part_files():
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        code = cs.main(["check", "--files"])
    expect(code == 0, err.getvalue().strip())


def part_private(profile):
    section, names = everyone(profile)
    for path, mode in ((db.files(), 0o700), (db.files() / "pg_service.conf", 0o600), (db.files() / "pgpass", 0o600)):
        expect(path.exists() and stat.S_IMODE(path.stat().st_mode) == mode, f"chmod {mode:o} {path}")
    expect(section["host"] in LOCAL or section.get("sslmode") in ("require", "verify-full"), "the connection is not encrypted: set sslmode")
    expect(section["user"] in names, f"no password here for {section['user']}: run setup, or copy pgpass from the other machine")


def part_logins(profile):
    for user in everyone(profile)[1]:
        level, = db.query(profile, user, "select json_agg(config.my_level());")
        expect(level, f"{user} connects but is not listed or is retired")


def part_same(profile):
    user = everyone(profile)[0]["user"]

    def run(sql, *_):
        rows = db.query(profile, user, sql)
        return subprocess.CompletedProcess([], 0, json.dumps(rows), "")
    body = cs.body_of(cs.read_schema(run), cs.files_in(cs.ROOT))
    page = (cs.ROOT / cs.PAGE).read_text(encoding="utf-8").partition("\n")[2]
    if body != page:
        theirs, ours = set(body.splitlines()), set(page.splitlines())
        odd = sorted(theirs - ours) + sorted(ours - theirs)
        raise Stop(f"the database is not what the SQL files make: run setup again for new files; else see {odd[0][:120]!r}")


def part_rights(profile):
    user = everyone(profile)[0]["user"]
    for sql in ("update config.ask set words = words where false", "delete from config.task where false"):
        try:
            db.query(profile, user, sql + ";")
        except db.Refused as why:
            expect("42501" in str(why), str(why))
        else:
            raise Stop(f"{user} may do this directly: {sql}")


def part_public(profile):
    user = everyone(profile)[0]["user"]
    rows = db.query(profile, user, "select coalesce(json_agg(rolname), '[]') from pg_roles where rolname in "
                                   "('anon', 'authenticated', 'service_role') and has_schema_privilege(oid, 'config', 'usage');")
    expect(not rows, f"{', '.join(rows)} can reach the config schema")


def part_waiting(profile):
    room = db.waiting_room(profile)
    left = {place: len(db.kept(room, place)) for place in ("waiting", "refused")}
    expect(not any(left.values()), f"{left['waiting']} writes wait and {left['refused']} were refused: config_db.py waiting")


def part_size(profile):
    """The alarm comes while there is still room to decide (Supabase's free plan holds 500 MB)."""
    user = everyone(profile)[0]["user"]
    got = db.query(profile, user, "select json_build_object('bytes', pg_database_size(current_database()), 'largest', (select json_agg(t) from "
                                  "(select c.relname as name, pg_total_relation_size(c.oid) as bytes from pg_class c join pg_namespace n on n.oid = "
                                  "c.relnamespace where n.nspname = 'config' and c.relkind = 'r' order by 2 desc limit 2) t));")
    largest = ", ".join(f"{t['name']} {t['bytes'] / 1e6:.0f} MB" for t in got["largest"] or [])
    expect(got["bytes"] < SIZE_ALARM, f"it holds {got['bytes'] / 1e6:.0f} MB, most of it in {largest}: shorten the time old rows stay (tidy), or take a larger plan")


def backups(profile):
    return sorted((db.waiting_room(profile) / "backup").glob("*.sql"))


def part_backup(profile):
    if not backups(profile) and not config_home.is_home()[0]:
        raise Skip("the home machine keeps the backups")
    expect(backups(profile), "none yet: config_db_setup.py backup")
    age = time.time() - backups(profile)[-1].stat().st_mtime
    expect(age < BACKUP_FRESH_S, f"the newest is {age / 3600:.0f} h old: config_db_setup.py backup")


def part_restore(profile):
    if not backups(profile):
        raise Skip("no backup to try")
    try:
        with cs.empty_database() as run:
            cs.build(run, cs.files_in(cs.ROOT))
            done = run(backups(profile)[-1].read_text(encoding="utf-8"), "--single-transaction")
            expect(done.returncode == 0, "the newest backup does not load: " + " ".join(done.stderr.split())[-300:])
            expect(run("select count(*) from config.agent", "-At").stdout.strip() != "0", "the newest backup is empty")
    except cs.CannotRun as why:
        raise Skip(str(why))


def check(names=()):
    def line(part, test, *args):
        try:
            test(*args)
        except Skip as why:
            print(f"SKIP  {part}: {why}")
        except (Stop, db.Away, db.Refused, ValueError, KeyError) as why:
            print(f"FAIL  {part}: {why}")
            return 1
        else:
            print(f"PASS  {part}")
        return 0
    known = boundaries.profiles()
    unknown = [n for n in names if n not in known]
    if unknown:
        raise Stop(f"no profile {', '.join(unknown)} (bin/boundaries.py list)")
    failed, bases = line("SQL files and their page agree", part_files) + line("psql is installed", db.psql_path), 0
    for profile in names or known:
        if profile not in services():
            print(f"SKIP  {profile}: no database set up here; the rest of the config works without one")
            continue
        bases += 1
        parts = [("connection files are private and encrypted", part_private), ("each login connects", part_logins),
                 ("the database is what the SQL files make", part_same), ("agents cannot change rows directly", part_rights),
                 ("public roles reach nothing", part_public), ("no write is waiting or refused", part_waiting),
                 ("it has room", part_size), ("backup is under 26 h old", part_backup), ("the backup loads into an empty database", part_restore)]
        failed += sum(line(f"{profile}: {part}", test, profile) for part, test in parts)
    if bases:
        import orchestrator_log
        orchestrator_log.signal("config-db-check", databases=bases, failed=failed)
    print(f"config-db: {'OK' if not failed else f'{failed} to fix'}")
    return 1 if failed else 0


# --- backup -----------------------------------------------------------------------------------------------------------

def backup(profile):
    section, names = everyone(profile)
    tool = Path(db.psql_path()).with_name("pg_dump")
    done = subprocess.run([str(tool), "-w", "--data-only", "--schema=config", "--no-owner", "--enable-row-security",
                           f"service={profile} port={session_port(section['port'])}"], capture_output=True, text=True, timeout=300,
                          env=clean_env(PGSERVICEFILE=str(db.files() / "pg_service.conf"), PGPASSFILE=str(db.files() / "pgpass")))
    if done.returncode or "PostgreSQL database dump complete" not in done.stdout:
        raise Stop("no backup made: " + " ".join(done.stderr.split())[-300:])
    place = db.private(db.waiting_room(profile), "backup")
    path = place / time.strftime("%Y%m%dT%H%M%SZ.sql", time.gmtime())
    atomic_file.write_text(path, done.stdout, mode=0o600)
    for old in backups(profile)[:-BACKUPS_KEPT]:
        old.unlink()
    print(f"config-db: {profile} backed up to {path}")


def tidy(profile):
    """How many old rows left the database for a file: tasks finished 90 days ago that answer no ask, messages read 30 days ago.
    The clean-up login may delete nothing else (supabase/migrations/0004_row_rules.sql). Each row is on disk before it goes."""
    gone, user = 0, db.login_for(profile, "cleanup")
    for table, old in (("task", "finished_at < now() - interval '90 days' and ask_id is null"), ("message", "read_at < now() - interval '30 days'")):
        while True:
            rows = db.query(profile, user, f"select coalesce(json_agg(t), '[]') from (select * from config.{table} where {old} limit {TIDY_ROWS}) t;")
            if not rows:
                break
            path = db.private(db.waiting_room(profile), "archive") / time.strftime(f"{table}-%Y-%m.jsonl", time.gmtime())
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w", encoding="utf-8") as file:
                file.write("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
                file.flush()
                os.fsync(file.fileno())
            ids = ", ".join(f"'{row['id']}'" for row in rows)
            left = db.query(profile, user, f"with gone as (delete from config.{table} where id in ({ids}) returning id) select count(*) from gone;")
            gone += left
            if left < len(rows) or len(rows) < TIDY_ROWS:
                break
    return gone


def nightly():
    """One dump of each database this machine has, then its old rows go to a file, for the nightly job: a line for its log and one
    `config-backup` row."""
    made, tidied, failed = 0, 0, []
    for profile in [p for p in boundaries.profiles() if p in services()]:
        try:
            backup(profile)
            made += 1
            tidied += tidy(profile)
        except Exception as why:  # one profile's fault never costs the other its backup
            failed.append(f"{profile}: {' '.join(str(why).split())[:200] or type(why).__name__}")
    if not made and not failed:
        return "no database on this machine"
    try:
        orchestrator_log._append([{"t": "config-backup", "epoch": time.time(), "made": made, "tidied": tidied, "failed": len(failed)}],
                                 os.environ.get("AGENT_ORCHESTRATOR_LOG") or orchestrator_log.log_path())
    except OSError:
        pass  # the row is a count, the files are the backup
    return f"{made} made, {tidied} old rows moved to a file" + ("; FAILED " + "; ".join(failed) if failed else "")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("setup")
    one.add_argument("profile")
    one.add_argument("--host", required=True)
    one.add_argument("--owner", required=True)
    one.add_argument("--port", type=int, default=6543)
    one.add_argument("--db", default="postgres")
    one.add_argument("--ca")
    one.add_argument("--login", action="append", metavar="name:level")
    one.add_argument("--new-passwords", action="store_true")
    for word in ("check", "backup"):
        commands.add_parser(word).add_argument("profiles", nargs="*")
    args = parser.parse_args(argv)
    try:
        if args.command == "setup":
            return setup(args)
        if args.command == "check":
            return check(args.profiles)
        for profile in args.profiles or [p for p in boundaries.profiles() if p in services()]:
            backup(profile)
        return 0
    except (Stop, db.Away, db.Refused, KeyError, subprocess.TimeoutExpired) as why:
        print(f"config-db: {why}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
