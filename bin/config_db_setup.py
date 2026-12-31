#!/usr/bin/env python3
"""Set up and check the config database of a profile. Guide: references/config-database.md

  config_db_setup.py setup <profile> [--project NAME] [--org NAME] [--region CODE] [--login name:level ...]
        one browser sign-in to the profile's Supabase account, once; the rest goes by itself: finds the config project or makes
        it, runs the numbered SQL files, makes the logins, writes this machine's connection files. A new machine gets the
        connection from the project's Vault. Safe to run again.
        With --host H --owner U [--port 5432] [--db postgres] [--ca FILE] it takes any Postgres and asks for the password once.
  config_db_setup.py update [profile ...]    after a config update: the SQL files that are new
  config_db_setup.py keep [profile ...]      put the connection into the project's Vault (set-up and the nightly job do it)
  config_db_setup.py sql <profile>           run the SQL from stdin as the owner; a lasting change is a new numbered file
  config_db_setup.py api <profile> METHOD /v1/path   call Supabase's Management API on the config's own project, JSON body from stdin
  config_db_setup.py key <profile>           swap the sign-in's key for a token that opens the config's project alone (hidden prompt)
  config_db_setup.py own-logins <profile> <machine> [--on <ssh name>] [--only worker]   logins of its own for one machine, which replace the shared ones there
  config_db_setup.py retire-shared <profile>   stop the shared logins, once every machine has its own
  config_db_setup.py check [profile ...]     one line per part: PASS, FAIL with what to do, or SKIP with the reason
  config_db_setup.py close-area <profile> moved --moved-at <time> [--dry-run]
        end the copies of the area `moved`; rows under a live claim or made after that time stay; counts before and after

Levels for --login: worker, lead, orchestrator, human (the hook that writes the human's words), cleanup.
The account's key (<profile>.key) and all passwords, the owner's too, stay in this machine's private folder (mode 600), so that
agents change the database without a human. They reach a program through its environment, and are never shown or put on a
command line. The database gets only a SCRAM verifier of the logins made here.
"""
import argparse
import base64
import configparser
import contextlib
import fcntl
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
import config_db_account as account  # noqa: E402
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
TOKENS = "https://supabase.com/dashboard/account/tokens"
SIZE_ALARM = 300_000_000  # bytes, of the 500 MB of the free plan
TRAFFIC_ALARM = 1_300_000_000  # bytes a machine reads in a month: three of them stay under the 5 GB of the free plan
TRAFFIC_ALL_ALARM = 4_000_000_000  # bytes all machines read in a month, when the others' readings are known
TIDY_ROWS = 500
LATE_WAIT_S = 2 * 3600  # a write that waits longer than this was passed over by two hourly drains
MOVED = "moved"  # the area of the tasks whose real rows went to the open work record on 26 Dec 2026
CLOCK_OFF_S = 5


Stop = account.Stop


def own_folder():
    """The profiles whose databases this folder opens: every one from the config repository or outside a repository, else its own."""
    here = os.environ.get("CLAUDE_PROJECT_DIR") or str(Path.cwd())
    remote = boundaries.origin(here)
    mine = boundaries.matching(remote, here, fold=True)
    if not mine and (not remote or remote == boundaries.origin(cs.ROOT)):
        return list(boundaries.profiles())
    return mine or [boundaries.owner()]


# What an agent may call on the config's own project. Not here, because the answer holds a key or a password, or because it costs money,
# moves or ends the project (a new major Postgres can drop objects and outrun this machine's pg_dump): upgrade, api-keys, secrets, pgsodium, cli/login-role, claim-token, config/auth, reading postgrest, config/disk, branches, billing.
OPEN = {
    "GET": {"", "/health", "/readonly", "/upgrade/eligibility", "/upgrade/status", "/database/backups", "/advisors/performance", "/advisors/security",
            "/config/database/postgres", "/config/database/pooler", "/network-restrictions", "/ssl-enforcement", "/types/typescript",
            "/analytics/endpoints/usage.api-counts"},
    "POST": {"/restore", "/network-restrictions/apply"},
    "PUT": {"/config/database/postgres", "/ssl-enforcement"},
    "PATCH": {"/postgrest", "/config/database/pooler"},
}


def own_path(profile, method, path):
    """The path, when it is on the list and of the config's own project. The key may open other projects of the account, production among them."""
    ref, (clean, _, query) = ref_of(profile), path.partition("?")
    base = f"/v1/projects/{ref}"
    if not ref or not clean.startswith(base) or clean[len(base):] not in OPEN.get(method, ()) or not re.fullmatch(r"[A-Za-z0-9_.,=&-]*", query):
        raise Stop(f"not open to an agent. On {base if ref else '/v1/projects/<ref>'} these are: "
                   + "; ".join(f"{m} {', '.join(sorted(p or '(itself)' for p in paths))}" for m, paths in OPEN.items())
                   + ". SQL goes through `sql`; anything else is the human's, in the dashboard")
    return path


def shown(answer):
    """An answer without its connection strings: Supabase does not say whether the password in them is masked."""
    if isinstance(answer, dict):
        return {k: shown(v) for k, v in answer.items() if "connection" not in k.lower() or not isinstance(v, str)}
    return [shown(v) for v in answer] if isinstance(answer, list) else answer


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
    return db.services()


def pass_lines():
    try:
        return (db.files() / "pgpass").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def words_here(host, database, user=None):
    """{user: password} of one database, as this machine keeps them. Two projects can share a pooler's host and database name: with `user` only
    the logins of that user's project."""
    rows = [line.split(":", 4) for line in pass_lines() if line and line[0] != "#"]
    return {r[3]: re.sub(r"\\(.)", r"\1", r[4]) for r in rows if len(r) == 5 and r[0] == host and r[2] == database
            and (user is None or r[3].partition(".")[2] == user.partition(".")[2])}


def owner_here(profile):
    """The owner's user name, or ''. psql refuses a word it does not know in pg_service.conf, so it stands in a comment of pgpass."""
    start = f"# owner of {profile}: "
    return next((line[len(start):] for line in pass_lines() if line.startswith(start)), "")


def owner_word(profile):
    """(section, owner, password) with which this machine changes the database, or None."""
    section, owner = dict(services()[profile]), owner_here(profile)
    word = words_here(section["host"], section["dbname"]).get(owner)
    return (section, owner, word) if word else None


def keep_owner(profile, section, owner, password):
    lines = [line for line in pass_lines() if not line.startswith(f"# owner of {profile}: ")] + [f"# owner of {profile}: {owner}"]
    db.files().mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_file.write_text(db.files() / "pgpass", "".join(line + "\n" for line in lines), mode=0o600)
    write_files(profile, section, {owner: password})


def write_files(profile, section, passwords, only=False):
    """`only`: these logins replace every other one this machine had for that database, but the owner's."""
    home = db.files()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    home.chmod(0o700)
    parser = services()
    parser[profile] = section
    text = io.StringIO()
    parser.write(text, space_around_delimiters=False)
    atomic_file.write_text(home / "pg_service.conf", text.getvalue(), mode=0o600)
    start = {f"{section['host']}:*:{section['dbname']}:{user}:" for user in passwords}
    place = f"{section['host']}:*:{section['dbname']}:"

    def replaced(line):
        user = line[len(place):].partition(":")[0]
        return line.startswith(place) and user != owner_here(profile) and user.partition(".")[2] == section["user"].partition(".")[2]
    lines = [line for line in pass_lines() if not any(line.startswith(s) for s in start)
             and not (only and replaced(line))]
    escaped = {user: word.replace("\\", "\\\\").replace(":", "\\:") for user, word in passwords.items()}  # as libpq reads the file
    lines += [f"{section['host']}:*:{section['dbname']}:{user}:{word}" for user, word in escaped.items()]
    atomic_file.write_text(home / "pgpass", "".join(line + "\n" for line in lines), mode=0o600)


# --- set-up -----------------------------------------------------------------------------------------------------------

def clean_env(**extra):
    return {**{k: v for k, v in os.environ.items() if not k.startswith("PG")}, "PGCONNECT_TIMEOUT": "10", **extra}


def as_owner(section, owner, password, sql, limit_s=60):
    ssl = "".join(f" {k}='{section[k]}'" for k in ("sslmode", "sslrootcert") if k in section)
    where = f"host={section['host']} port={session_port(section['port'])} dbname={section['dbname']} user={owner}{ssl}"
    done = subprocess.run([db.psql_path(), "-X", "-q", "-A", "-t", "-w", "-v", "ON_ERROR_STOP=1", "-f", "-", where], input=sql,
                          env=clean_env(PGPASSWORD=password), capture_output=True, text=True, timeout=limit_s)
    if done.returncode:
        raise Stop("the database said: " + " ".join(done.stderr.split())[-400:])
    return done.stdout.strip()


def run_files(section, owner, password):
    """`supabase db push`: runs the files this database has not had yet and remembers them."""
    tool = account.supabase()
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


def usual(profile):
    """The logins a set-up makes: the shared ones, or this machine's own once it has them."""
    old = services()
    ending = old[profile]["user"].partition(".")[0].partition("_")[2] if profile in old else ""
    return [f"{name}_{ending}:{level}" if ending else row for row in LOGINS for name, _, level in [row.partition(":")]]


def the_project(word, args, known):
    """The one this machine knows or the human named, without a look at the account's others, which a one-project token may not list."""
    try:
        return account.project(word, args.profile, known, args.project or "", args.org or "", args.region)
    except Stop as why:
        if " 403 " not in str(why):
            raise
        if not (known or args.project):
            raise Stop(f"{why}. A one-project token can't look the project up: add --project <its id>, the part after /project/ in its dashboard address")
    account.awake(word, known or args.project)
    return known or args.project


def joined(args):
    """(section, owner, password or '') through the account's key. What another machine set up comes from the Vault."""
    profile, old = args.profile, services()
    word = account.key(profile) or account.sign_in(profile)
    known = old[profile]["user"].partition(".")[2] if profile in old else ""
    ref = the_project(word, args, known)
    section, owner = account.address(word, ref)
    kept = json.loads(account.connection(word, ref) or "{}")
    section.update(sslmode="verify-full", sslrootcert=known and old[profile].get("sslrootcert") or account.certificate(profile, kept.get("ca", "")))
    here, mine = words_here(section["host"], section["dbname"], owner), old[profile]["user"] if profile in old else ""
    own = "_" in mine.partition(".")[0] and mine in here  # this machine's own login stays its own
    # The home machine fills the Vault, so its own words are the newer ones; everywhere else the Vault's are.
    here = {**kept.get("passwords", {}), **here} if config_home.is_home()[0] else {**here, **kept.get("passwords", {})}
    if kept:
        section["user"] = mine if own else kept["user"]
        write_files(profile, section, here)
    if owner in here:
        with contextlib.suppress(Stop):
            as_owner(section, owner, here[owner], "select 1")
            return section, owner, here[owner]
    fresh, end = account.new_password(word, ref), time.monotonic() + 90
    while True:  # the pooler learns a new password a moment later
        try:
            as_owner(section, owner, fresh, "select 1")
            return section, owner, fresh
        except Stop:
            if time.monotonic() > end:
                raise
            time.sleep(3)


def setup(args):
    if args.profile not in boundaries.profiles():
        raise Stop(f"no profile {args.profile} (bin/boundaries.py list)")
    if not args.host:
        section, args.owner, password = joined(args)
        args.host, args.db = section["host"], section["dbname"]
        return build(args, wanted_logins(args.login or usual(args.profile)), section, password)
    if not args.owner:
        raise Stop("--host goes with --owner")
    if not (HOST.fullmatch(args.host) and USER.fullmatch(args.owner) and db.NAME.fullmatch(args.db)):
        raise Stop("--host, --owner or --db holds a character no database address has")
    wanted = wanted_logins(args.login or usual(args.profile))
    port = args.port or (6543 if (args.host or "").endswith(".pooler.supabase.com") else 5432)  # only that pooler has the second port
    section = {"host": args.host, "port": str(port), "dbname": args.db}
    if args.ca:
        ca = Path(args.ca).expanduser().resolve()
        if not ca.is_file() or "'" in str(ca):
            raise Stop(f"--ca: no file {ca}")
        section.update(sslmode="verify-full", sslrootcert=str(ca))
    else:
        section["sslmode"] = "disable" if args.host in LOCAL else "require"
    db.psql_path()
    password = words_here(args.host, args.db).get(args.owner) or ask_password(args.owner)
    return build(args, wanted, section, password)


def build(args, wanted, section, password):
    """The SQL files, the logins and this machine's files. Both ways to an owner end here."""
    if section["host"] not in LOCAL and (why := not_landed()):  # a branch tries its files in a database of its own machine
        raise Stop(f"the SQL files of {cs.ROOT} do not run for {args.profile}: {why}")
    as_owner(section, args.owner, password, "select 1")
    run_files(section, args.owner, password)
    there = set(as_owner(section, args.owner, password, "select login from config.agent where retired_at is null").splitlines())
    fresh = {n for n in wanted if n not in there}
    make = "".join(f"select config.agent_add('{n}', '{GROUPS[wanted[n]]}', '{'worker' if wanted[n] == 'cleanup' else wanted[n]}');"
                   for n in sorted(fresh))
    fresh |= set(as_owner(section, args.owner, password, make + "select config.agent_logins()").split())
    here = set(words_here(args.host, args.db))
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
    keep_owner(args.profile, section, args.owner, password)
    print(f"config-db: {args.profile} is set up; new passwords for: {', '.join(p.split('.')[0] for p in passwords) or 'none'}")
    if elsewhere:
        print(f"config-db: {', '.join(elsewhere)} already had a password on another machine. Copy pgpass from there, or run "
              "this again with --new-passwords, which locks the other machine out until it gets the new file.")
    if config_home.is_home()[0] and account.key(args.profile):
        print("config-db: the connection " + ("went to" if keep(args.profile) else "is in") + " the project's Vault")
    return check([args.profile])


def own_logins(profile, machine, on="", only=()):
    """A set of logins for one machine, so a row says which machine wrote it and one machine can be locked out alone. ON: its ssh name; the
    passwords go there through ssh and are shown nowhere. They replace the shared logins on that machine at once. ONLY: a machine that somebody
    else administers, or whose disk is not encrypted, gets the worker's alone."""
    if not re.fullmatch(r"[a-z][a-z0-9]{1,15}", machine):
        raise Stop("name the machine with 2 to 16 small letters or digits")
    who = owner_word(profile)
    if not who:
        raise Stop(f"no owner's password for {profile} here: config_db_setup.py setup {profile}")
    section, owner, password = who
    wanted = {f"{name}_{machine}": level for name, _, level in (row.partition(":") for row in LOGINS) if not only or name in only}
    there = set(as_owner(section, owner, password, "select login from config.agent where retired_at is null").splitlines())
    as_owner(section, owner, password, "".join(
        f"select config.agent_add('{n}', '{GROUPS[level]}', '{'worker' if level == 'cleanup' else level}');" for n, level in wanted.items() if n not in there) or "select 1")
    words = {full_name(n, owner): secrets.token_urlsafe(32) for n in wanted}
    as_owner(section, owner, password, "".join(f"alter role {user.partition('.')[0]} password '{scram(word)}';" for user, word in words.items()))
    new = {**{k: v for k, v in section.items()}, "user": full_name(next(reversed(wanted)), owner)}  # worker stands last in LOGINS
    if on:
        ca = Path(new.pop("sslrootcert", "") or os.devnull).read_text(encoding="utf-8")
        import machine_allocator  # its one way to another machine: it refuses one he put to sleep
        done = subprocess.run([*machine_allocator.ssh_argv(on), "python3 ~/.agents/bin/config_db_setup.py take-logins"], capture_output=True, text=True, timeout=60,
                              input=json.dumps({"profile": profile, "section": new, "ca": ca, "words": words}))
        if done.returncode:
            raise Stop(f"{on} did not take its logins: {(done.stderr or done.stdout).strip()[-300:]}. Its old ones still work")
        said = done.stdout.strip() or "did not try it: its config is older than this command"
    else:
        write_files(profile, new, words, only=True)
        said = first_use(profile, words)
    if not said.startswith(WORKS):
        raise Stop(f"{machine} has its logins for {profile}, but {said}. The same line can run again")
    print(f"config-db: {machine} {said}")


WORKS = "reads and writes "


def first_use(profile, users):
    """Whether this machine works with its new logins: each one connects, and one message to itself goes out and comes back as its agents' do."""
    def ask(what, **values):
        code, got = db.run("do", what, values, profile=profile)
        if code or got.get("queued"):
            raise Stop(got.get("refused") or got.get("away"))
        return got
    try:
        for user in users:
            db.query(profile, user, "select json_agg(config.my_level());")
        start = time.monotonic()
        sent = ask("message_send", to=db.login_for(profile).partition(".")[0], body="first use of this machine's login")["id"]
        back = [row["attempt"] for row in ask("message_take", limit="100", lease="1 second")["rows"] if row["id"] == sent]
        took = time.monotonic() - start
        if back:
            ask("message_read", id=sent, attempt=str(back[0]))  # nothing stays open
        elif db.query(profile, db.login_for(profile), f"select to_json(count(*)) from config.message where id = '{sent}' and to_agent = session_user;") != 1:
            raise Stop("what it wrote did not come back")  # a full inbox hands out its 100 oldest first, so ours is there and not among them
    except (Stop, db.Away, db.Refused, db.Wrong) as why:
        return f"can't use the database: {why}"
    return f"{WORKS}the {profile} database ({took:.1f} s)"


def take_logins(text):
    """The other end of own_logins: it says there whether they work."""
    got = json.loads(text)
    profile, section = got["profile"], got["section"]
    if profile not in boundaries.profiles():
        raise Stop(f"no profile {profile} on this machine")
    if got.get("ca"):
        section["sslrootcert"] = account.certificate(profile, got["ca"])
    write_files(profile, section, got["words"], only=True)
    print(first_use(profile, got["words"]))


def retire_shared(profile):
    """Stops the logins every machine shared, once each machine has its own. Their rows stay."""
    who = owner_word(profile)
    if not who:
        raise Stop(f"no owner's password for {profile} here")
    if "_" not in services()[profile]["user"].partition(".")[0]:
        raise Stop("this machine still works with the shared logins: own-logins first, on every machine")
    names = [row.partition(":")[0] for row in LOGINS]
    there = as_owner(*who, "select login from config.agent where retired_at is null").splitlines()
    as_owner(*who, "".join(f"select config.agent_retire('{n}');" for n in names if n in there) or "select 1")
    print(f"config-db: {profile}: {len(set(names) & set(there))} shared logins stopped")


def not_landed():
    """Why the SQL files of this checkout may not go into a database; '' once its commit is in origin/main and no file there is loose."""
    git = lambda *words: subprocess.run(["git", "-C", str(cs.ROOT), *words], capture_output=True, text=True, timeout=60)  # noqa: E731
    if git("merge-base", "--is-ancestor", "HEAD", "origin/main").returncode:
        return "its commit is not in origin/main"
    loose = git("status", "--porcelain", "--untracked-files=all", "--", cs.FILES)
    if loose.returncode or loose.stdout.strip():
        return f"{cs.FILES} holds a change that is not committed"
    return ""


def update(profile):
    """True when the database got SQL files it did not have. The files ran on an empty database before they landed."""
    with open(db.private(db.waiting_room(profile), "update") / "lock", "w") as lock:  # sessions that start together ask together
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            part_same(profile)
            return False
        except Stop:
            pass
        if why := not_landed():  # a branch or a half-written file never reaches a database
            raise Stop(f"the SQL files of {cs.ROOT} do not run for {profile}: {why}")
        who = owner_word(profile)
        if not who:
            raise Stop(f"{profile} has new SQL files and no owner's password here: config_db_setup.py setup {profile}")
        run_files(*who)
        part_same(profile)
        return True


def poke(root=None):
    """Starts `update` of the checkout at `root` (this one) in the background after a config update brought SQL files. What it said stands in update.log."""
    root = Path(root or cs.ROOT).resolve()  # a lander runs from a worktree that is removed a moment later
    with open(db.private(db.files(), "log") / "update.log", "w") as log:
        subprocess.Popen([sys.executable, str(root / "bin" / Path(__file__).name), "update"], cwd=root,  # for every profile, whichever folder started it
                         env={k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


def connection(profile):
    section = dict(services()[profile])
    ca = Path(section.pop("sslrootcert", "") or os.devnull)
    return json.dumps({"user": section["user"], "ca": ca.read_text(encoding="utf-8"),
                       "passwords": words_here(section["host"], section["dbname"], section["user"])}, sort_keys=True)


def ref_of(profile):
    return services()[profile]["user"].partition(".")[2]


def keep(profile):
    word = account.key(profile)
    if not word:
        raise Stop(f"no account key for {profile}: config_db_setup.py setup {profile}")
    if not owner_word(profile):
        raise Stop(f"no owner's password for {profile} here: config_db_setup.py setup {profile}")
    return account.put_connection(word, ref_of(profile), connection(profile))


# --- check ------------------------------------------------------------------------------------------------------------

class Skip(Exception):
    pass


class Wide(Skip):
    """The key opens more than it should and nobody but its owner can end that: a step of the one sitting, never a pass."""


def expect(ok, why):
    if not ok:
        raise Stop(why)


def everyone(profile):
    section = services()[profile]
    return section, [user for user in words_here(section["host"], section["dbname"], section["user"]) if user != owner_here(profile)]


def part_files():
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        code = cs.main(["check", "--files"])
    expect(code == 0, err.getvalue().strip())


def part_private(profile):
    section, names = everyone(profile)
    for path, mode in ((db.files(), 0o700), (db.files() / "pg_service.conf", 0o600), (db.files() / "pgpass", 0o600)):
        expect(path.exists() and stat.S_IMODE(path.stat().st_mode) == mode, f"chmod {mode:o} {path}")
    expect(not account.key(profile) or stat.S_IMODE(account.key_file(profile).stat().st_mode) == 0o600, f"chmod 600 {account.key_file(profile)}")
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
        raise Stop(f"the database is not what the SQL files make: run update for new files; else see {odd[0][:120]!r}")


def part_rights(profile):
    user = everyone(profile)[0]["user"]
    for sql in ("update config.ask set words = words where false", "delete from config.task where false"):
        try:
            db.query(profile, user, sql + ";")
        except db.Refused as why:
            expect("42501" in str(why), str(why))
        else:
            raise Stop(f"{user} may do this directly: {sql}")


def part_owner(profile):
    if not owner_word(profile):
        if not config_home.is_home()[0]:
            raise Skip("the home machine does it")
        raise Stop(f"no owner's password here: config_db_setup.py setup {profile}")
    as_owner(*owner_word(profile), "select 1")


def part_alone(profile):
    if not (config_home.is_home()[0] and ref_of(profile) and account.key(profile)):
        raise Skip("the home machine asks, with the account's key")
    try:
        account.alone(account.key(profile), account.api(account.key(profile), "GET", f"/v1/projects/{ref_of(profile)}")["organization_slug"])
    except Stop as why:
        if " 403 " in str(why):
            raise Skip("the key here may not read the members of its organization: look there yourself")
        raise


def part_kept(profile):
    if not config_home.is_home()[0]:
        raise Skip("the home machine keeps it")
    if not ref_of(profile):
        raise Skip("only a Supabase project has a Vault")
    word = account.key(profile)
    expect(word, f"no account key here: config_db_setup.py setup {profile}")
    expect(account.connection(word, ref_of(profile)) == connection(profile), f"the connection there is missing or old: config_db_setup.py keep {profile}")


def others(word, ref):
    """The other projects this key lists, or None when it may not list any: then nothing is known about them."""
    try:
        return [account.ident(p) for p in account.api(word, "GET", "/v1/projects") if account.ident(p) != ref]
    except Stop as why:
        if " 403 " in str(why):
            return None
        raise


def opens(word, ref):
    try:
        return bool(account.api(word, "GET", f"/v1/projects/{ref}"))
    except Stop as why:
        if " 403 " in str(why) or " 404 " in str(why):
            return False
        raise


def seen_file(profile):
    """The other projects of the account, as the last key that could list them saw them: a narrow key is tried on each."""
    return db.files() / f"{profile}.others"


def seen(profile):
    try:
        return json.loads(seen_file(profile).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def remember(profile, listed):
    """Only adds, and only what a key kept here lists: a new token never shortens the list it is tried on."""
    if set(listed or ()) - set(seen(profile)):
        atomic_file.write_text(seen_file(profile), json.dumps(sorted({*seen(profile), *listed})), mode=0o600)


def opened(profile, word):
    """(the other projects this key opens, was there anything to try, what it lists)"""
    listed, known = others(word, ref_of(profile)), seen(profile)
    return sorted({*(listed or ()), *(r for r in known if r not in (listed or ()) and opens(word, r))}), listed is not None or bool(known), listed


def new_key(profile):
    """Swaps the full key of the browser sign-in for a token that opens the config's project alone."""
    ref, old = ref_of(profile), account.key(profile)
    if not ref:
        raise Stop(f"{profile} has no Supabase project here: config_db_setup.py setup {profile}")
    word = ask_password(f"the one-project token of {profile}").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,}", word):
        raise Stop("that is no token. Nothing was changed")
    if old:
        with contextlib.suppress(Stop):
            remember(profile, others(old, ref))  # what the new one must not open
    try:
        account.api(word, "GET", f"/v1/projects/{ref}")
        account.connection(word, ref)
        account.sql(word, ref, "do $$ begin create schema config_key_probe; drop schema config_key_probe; end $$")  # the nightly job writes with it
        more, tried, _ = opened(profile, word)
    except Stop as why:
        raise Stop(f"this token does not do what the nightly job needs, so the old key stays: {str(why).split(';')[0]}")
    if more:
        raise Stop(f"this token opens {len(more)} other projects as well: choose only the config's project when you make it. Nothing was changed")
    account.keep_key(profile, word)
    print(f"config-db: {profile} has the new token. " + ("It opens the config's project alone. " if tried else "Whether it opens other projects could not be tried here. ")
          + f"Last, delete the old one of {profile}, in the same window (Supabase lets no program do it; your other accounts hold rows of the same name that are in use): the row marked LEGACY that ends in {os.uname().nodename.split('.')[0]}. {TOKENS}")
    return 0


def known_wide(profile):
    """The key that lies here has listed other projects before: a new one is always written after the list of what it must not open."""
    try:
        return bool(seen(profile)) and seen_file(profile).stat().st_mtime_ns >= account.key_file(profile).stat().st_mtime_ns
    except OSError:
        return False


def part_key(profile):
    """A key that is known to open more is named and not tried again: each try would list the account's other projects."""
    if not (ref_of(profile) and account.key(profile)):
        raise Skip("no Supabase key on this machine")
    if known_wide(profile):
        raise Wide(f"NOT FINISHED: the key opens {len(seen(profile))} other projects; the owner's one sitting ends it (config_db_setup.py key {profile})")
    more, tried, listed = opened(profile, account.key(profile))
    remember(profile, listed)
    if not tried:
        raise Skip("this key may not list the account's projects, and no earlier one did here")
    expect(not more, f"the key here opens {len(more)} other projects of the account: make a token named dotagents-config-{profile} for the config's project alone at {TOKENS} "
                     f"(references/config-database.md), then config_db_setup.py key {profile}")


def part_public(profile):
    user = everyone(profile)[0]["user"]
    rows = db.query(profile, user, "select coalesce(json_agg(rolname), '[]') from pg_roles where rolname in "
                                   "('anon', 'authenticated', 'service_role') and has_schema_privilege(oid, 'config', 'usage');")
    expect(not rows, f"{', '.join(rows)} can reach the config schema")


def part_waiting(profile, refused_by_plan=False):
    """A reading only: the calls and the hourly drain send. A short wait is no fault."""
    room = db.waiting_room(profile)
    if refused_by_plan and not db.kept(room, "refused"):
        raise Skip("what waits goes out when the database answers again")
    late = 0 if refused_by_plan else sum(db.age_s(path) > LATE_WAIT_S for place in db.LISTS for path in db.kept(room, place))
    refused = len(db.kept(room, "refused"))
    expect(not late and not refused, f"{late} writes have waited over {LATE_WAIT_S // 3600} h and {refused} were refused: config_db.py waiting")


def part_size(profile):
    """The alarm comes while there is still room to decide (Supabase's free plan holds 500 MB)."""
    user = everyone(profile)[0]["user"]
    got = db.query(profile, user, "select json_build_object('bytes', pg_database_size(current_database()), 'largest', (select json_agg(t) from "
                                  "(select c.relname as name, pg_total_relation_size(c.oid) as bytes from pg_class c join pg_namespace n on n.oid = "
                                  "c.relnamespace where n.nspname = 'config' and c.relkind = 'r' order by 2 desc limit 2) t));")
    largest = ", ".join(f"{t['name']} {t['bytes'] / 1e6:.0f} MB" for t in got["largest"] or [])
    expect(got["bytes"] < SIZE_ALARM, f"it holds {got['bytes'] / 1e6:.0f} MB, most of it in {largest}: shorten the time old rows stay (tidy), or take a larger plan")


def learn_first_day(profile):
    """The plan's month starts on the day the project was made (its organization was made with it). Asked once; the 1st while unknown."""
    place = db.private(db.waiting_room(profile), "traffic") / "first-day"
    if not place.exists():
        with contextlib.suppress(db.Away, db.Refused, ValueError, KeyError, TypeError):
            day = db.query(profile, everyone(profile)[0]["user"], "select to_json(extract(day from min(created_at) at time zone 'utc')::int) from config.agent;")
            atomic_file.write_text(place, str(int(day)))


def others_reach(profile, since):
    """{machine: bytes its month reaches} as the other machines last reported it (db.report_traffic)."""
    import record_sync
    got = db.query(profile, everyone(profile)[0]["user"], "select coalesce(json_object_agg(kpi, value), '{}') from (select distinct on (kpi) kpi, value "
                   f"from config.kpi_reading where kpi like 'traffic.%' and measured_at >= to_timestamp({since:.0f}) order by kpi, measured_at desc) t;")
    return {kpi.partition(".")[2]: float(value) for kpi, value in got.items() if kpi != f"traffic.{record_sync.me()}"}


def part_traffic(profile):
    """What this month reaches, for all machines that reported or else this one alone, and the three that ask the most."""
    learn_first_day(profile)
    got, others = db.forecast(profile), {}
    with contextlib.suppress(db.Away, db.Refused, ValueError, KeyError, TypeError, AttributeError):
        others = others_reach(profile, got["start"])
    day = lambda at: time.strftime("%d %b", time.gmtime(at))
    whole = got["month"] + sum(others.values())
    who = f"all {len(others) + 1} machines that reported" if others else "this machine only (no other reported)"
    top = ", ".join(f"{name} {size / 1e6:.0f}" for name, size in got["top"]) or "nothing"
    said = (f"{whole / 1e6:.0f} MB by {day(got['end'])}, {who}; {got['used'] / 1e6:.0f} read here since {day(got['start'])}; "
            f"MB in the last day: {top}")
    expect(whole < (TRAFFIC_ALL_ALARM if others else TRAFFIC_ALARM), said)
    return said


def part_clock(profile):
    """Lines of two machines are put in order by their own clocks, so a clock that is off mixes them up."""
    start = time.time()
    there = db.query(profile, everyone(profile)[0]["user"], "select to_json(extract(epoch from clock_timestamp()));")
    off = there - (start + time.time()) / 2
    expect(abs(off) < CLOCK_OFF_S + (time.time() - start) / 2, f"this machine's clock is {off:.0f} s off the database's: switch on network time")


def check(names=()):
    refused_by_plan = set()  # one cause gets one line, however many parts meet it

    def line(part, test, *args):
        try:
            said = test(*args)
        except Skip as why:
            print(f"SKIP  {part}: {why}")
        except db.Restricted as why:
            if args[0] in refused_by_plan:
                print(f"SKIP  {part}: refused, as said above")
                return 0
            refused_by_plan.add(args[0])
            print(f"FAIL  {args[0]}: {why}. Work goes on from this machine's files")
            return 1
        except (Stop, db.Away, db.Refused, ValueError, KeyError) as why:
            print(f"FAIL  {part}: {why}")
            return 1
        else:
            print(f"PASS  {part}" + (f": {said}" if test is part_traffic else ""))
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
                 ("agents can change the database without a human", part_owner), ("a new machine finds the connection in the Vault", part_kept),
                 ("nobody else is in its organization", part_alone),
                 ("the key opens this project alone", part_key), ("public roles reach nothing", part_public), ("no write waits long or was refused", part_waiting),
                 ("it has room", part_size), ("its traffic is small", part_traffic), ("the clocks agree", part_clock)]
        failed += sum(line(f"{profile}: {part}", test, profile, *([profile in refused_by_plan] if test is part_waiting else [])) for part, test in parts)
    if bases:
        import orchestrator_log
        orchestrator_log.signal("config-db-check", databases=bases, failed=failed)
    print(f"config-db: {'OK' if not failed else f'{failed} to fix'}")
    return 1 if failed else 0


# --- old copies -----------------------------------------------------------------------------------------------------

def close_area(profile, area, moved_at, dry=False):
    """Ends the copies of the area `moved`, so no reading shows them as open work. A question one still asked goes to its text.
    Left alone: a row under a live claim, one made after `moved_at`, the time the copies were made, and one whose id has no line in
    the open work. The dry run names those, to the terminal alone: their titles go into no file."""
    if area != MOVED:
        raise Stop(f"only the area {MOVED} is closed this way, not {area!r}")
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)", moved_at):
        raise Stop(f"--moved-at is a time with its zone, such as 2026-01-31T09:30:00Z, not {moved_at!r}")
    who = owner_word(profile) if profile in services() else None
    if not who:
        raise Stop(f"no owner's password for {profile} here: run it on the home machine")
    ours = f"area = {db.literal(MOVED)} and status in ('open', 'claimed', 'waiting')"
    live, later = "(status = 'claimed' and lease_until > clock_timestamp())", f"created_at > {db.literal(moved_at)}::timestamptz"

    # A copy carries the id of its row of the open work in its text. A text with no id, or an unknown one, was copied by nobody.
    pattern = db.literal('"id": ?"([^"]+)"')
    uncopied = (f"coalesce(substring(task.body from {pattern}), '') not in (select substring(line from {pattern}) "
                f"from config.record where store = 'obligations' and line ~ {pattern})")

    def ask(sql):
        return json.loads(as_owner(*who, sql))

    if ask(f"select to_json({db.literal(moved_at)}::timestamptz > clock_timestamp());"):
        raise Stop(f"--moved-at is in the future: {moved_at}")

    def count():
        got = ask(f"select coalesce(json_object_agg(status, n), '{{}}') from (select status, count(*) as n "
                  f"from config.task where area = {db.literal(MOVED)} group by status) t;")
        return ", ".join(f"{got.get(s, 0)} {s}" for s in ("open", "claimed", "waiting", "done", "dropped"))

    def left():
        return ask(f"select json_build_object('close', count(*) filter (where not {live} and not ({later}) and not ({uncopied})), "
                   f"'live', count(*) filter (where {live}), 'later', count(*) filter (where {later} and not {live}), "
                   f"'uncopied', count(*) filter (where {uncopied} and not {live} and not ({later}))) "
                   f"from config.task where {ours};")

    def skipped(got):
        total = got["live"] + got["later"] + got["uncopied"]
        return total, (f"{total} ({got['live']} under a live claim, {got['later']} made after the move, "
                       f"{got['uncopied']} with no row in the open work)")

    print(f"config-db: {profile}, tasks of the area {MOVED}, before: {count()}")
    if dry:
        rows = ask(f"select coalesce(json_agg(t order by t.created_at, t.id), '[]') from (select id, title, created_at, {live} as live, "
                   f"{later} as later, {uncopied} as uncopied from config.task where {ours}) t where live or later or uncopied;")
        for row in rows:
            why = [text for key, text in (("live", "under a live claim"), ("later", "made after the move"),
                                          ("uncopied", "no row in the open work")) if row[key]]
            title = "".join(c if c.isprintable() else " " for c in row["title"])
            print(f"  {row['id']}  {row['created_at']}  {title}  (skipped: {'; '.join(why)})")
        got = left()
        print(f"config-db: dry run: {got['close']} would be closed, skipped {skipped(got)[1]}; nothing was changed")
        return
    as_owner(*who, f"""update config.task set status = 'dropped', outcome = 'moved to the open work record', owner = coalesce(owner, created_by),
        body = case when question is null then body else concat_ws(E'\\n\\n', nullif(body, ''), 'Asked: ' || question) end,
        needs_level = null, question = null, lease_until = null, finished_at = clock_timestamp(), updated_at = clock_timestamp()
        where {ours} and not {live} and not ({later}) and not ({uncopied});""")
    got = left()
    total, said = skipped(got)
    print(f"config-db: {profile}, tasks of the area {MOVED}, after: {count()}")
    print(f"config-db: skipped {said}")
    import orchestrator_log
    orchestrator_log.signal("config-db-old-copies", left=got["close"], skipped=total)


# --- the night --------------------------------------------------------------------------------------------------------

def tidy(profile):
    """How many old rows left the database for a file: tasks finished 90 days ago that answer no ask, messages 30 days after they were sent, older versions of an item 30 days after they were written.
    The clean-up login may delete nothing else (supabase/migrations/0004_row_rules.sql). Each row is on disk before it goes."""
    if not db.holds(profile, "cleanup"):  # a machine with the worker's login alone: the human's own machine does it
        return 0
    gone, user = 0, db.login_for(profile, "cleanup")
    for table, key, old in (("task", ("id",), "finished_at < now() - interval '90 days' and ask_id is null"),
                            ("message", ("id",), "created_at < now() - interval '30 days'"),
                            ("item_was", ("id", "rev"), "written_at < now() - interval '30 days'")):
        while True:
            rows = db.query(profile, user, f"select coalesce(json_agg(t), '[]') from (select * from config.{table} where {old} limit {TIDY_ROWS}) t;")
            if not rows:
                break
            path = db.private(db.waiting_room(profile), "archive") / time.strftime(f"{table}-%Y-%m.jsonl", time.gmtime())
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w", encoding="utf-8") as file:
                file.write("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
                file.flush()
                os.fsync(file.fileno())
            ids, names = ", ".join("(" + ", ".join(db.literal(str(row[k])) for k in key) + ")" for row in rows), ", ".join(key)
            left = db.query(profile, user, f"with gone as (delete from config.{table} where ({names}) in ({ids}) returning id) select count(*) from gone;")
            gone += left
            if left < len(rows) or len(rows) < TIDY_ROWS:
                break
    return gone


def nightly():
    """The old rows of each database this machine has go to a file, for the nightly job: a line for its log and one `config-tidy` row."""
    seen, tidied, failed, more = 0, 0, [], []
    for profile in [p for p in boundaries.profiles() if p in services()]:
        try:
            word = account.key(profile) if config_home.is_home()[0] else ""
            if word and account.awake(word, ref_of(profile), wait=False):
                more.append(f"{profile} was paused and wakes up")
                continue
            tidied += tidy(profile)
            seen += 1
            if word:
                more += [f"{profile} got new SQL files"] if update(profile) else []
                more += [f"{profile}'s new connection to its Vault"] if keep(profile) else []
        except Exception as why:  # one profile's fault never costs the other its turn
            failed.append(f"{profile}: {' '.join(str(why).split())[:200] or type(why).__name__}")
    for path in sorted(db.files().glob("*.instance")):  # an agent's own database: Supabase pauses a free project after a week without use
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            as_owner(row["section"], row["owner"], row["password"], "select 1", limit_s=20)
            seen += 1
        except Exception as why:
            failed.append(f"{path.stem}: {' '.join(str(why).split())[:200]} (paused? Restore it in Supabase's dashboard)")
    if not seen and not failed and not more:
        return "no database on this machine"
    try:
        orchestrator_log._append([{"t": "config-tidy", "epoch": time.time(), "databases": seen, "tidied": tidied, "failed": len(failed)}],
                                 os.environ.get("AGENT_ORCHESTRATOR_LOG") or orchestrator_log.log_path())
    except OSError:
        pass  # the row is a count
    return f"{seen} looked after, {tidied} old rows moved to a file" + "".join(", " + m for m in more) + ("; FAILED " + "; ".join(failed) if failed else "")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("setup")
    one.add_argument("profile")
    one.add_argument("--host")
    one.add_argument("--owner")
    one.add_argument("--project")
    one.add_argument("--org")
    one.add_argument("--region", default="ap-southeast-1")
    one.add_argument("--port", type=int)
    one.add_argument("--db", default="postgres")
    one.add_argument("--ca")
    one.add_argument("--login", action="append", metavar="name:level")
    one.add_argument("--new-passwords", action="store_true")
    for word in ("check", "update", "keep"):
        commands.add_parser(word).add_argument("profiles", nargs="*")
    for word in ("sql", "key"):
        commands.add_parser(word).add_argument("profile")
    own = commands.add_parser("own-logins")
    own.add_argument("profile")
    own.add_argument("machine")
    own.add_argument("--on", default="", metavar="ssh name")
    own.add_argument("--only", action="append", choices=["worker"])
    commands.add_parser("retire-shared").add_argument("profile")
    old = commands.add_parser("close-area")
    old.add_argument("profile")
    old.add_argument("area")
    old.add_argument("--moved-at", required=True, metavar="time", help="when the copies were made, with its zone")
    old.add_argument("--dry-run", action="store_true")
    commands.add_parser("take-logins")
    call = commands.add_parser("api")
    for word in ("profile", "method", "path"):
        call.add_argument(word)
    args = parser.parse_args(argv)
    try:
        if args.command == "take-logins":
            take_logins(sys.stdin.read())
            return 0
        mine = own_folder()
        for profile in [args.profile] if "profile" in args else args.profiles:
            if profile in boundaries.profiles() and profile not in mine:
                raise Stop(f"this folder belongs to {', '.join(mine)}: the database of {profile} is not opened from here")
        if args.command == "setup":
            return setup(args)
        if args.command == "key":
            return new_key(args.profile)
        if args.command == "own-logins":
            own_logins(args.profile, args.machine, args.on, args.only or ())
            return 0
        if args.command == "retire-shared":
            retire_shared(args.profile)
            return 0
        if args.command == "close-area":
            close_area(args.profile, args.area, args.moved_at, args.dry_run)
            return 0
        if args.command == "check":
            return check(args.profiles or mine)
        if args.command == "api":
            body = "" if sys.stdin.isatty() else sys.stdin.read()
            print(json.dumps(shown(account.api(account.key(args.profile), args.method.upper(), own_path(args.profile, args.method.upper(), args.path), json.loads(body) if body.strip() else None))))
            return 0
        if args.command == "sql":
            who = owner_word(args.profile)
            if not who:
                raise Stop(f"no owner's password for {args.profile} here: config_db_setup.py setup {args.profile}")
            print(as_owner(*who, sys.stdin.read()))
            return 0
        for profile in args.profiles or [p for p in mine if p in services()]:
            if args.command == "update":
                print(f"config-db: {profile} " + ("got its new SQL files" if update(profile) else "has every SQL file"))
            else:
                print(f"config-db: the connection of {profile} " + ("went to" if keep(profile) else "is in") + " its Vault")
        return 0
    except (Stop, db.Away, db.Refused, KeyError, subprocess.TimeoutExpired) as why:
        print(f"config-db: {why}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
