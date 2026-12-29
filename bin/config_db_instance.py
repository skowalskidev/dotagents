#!/usr/bin/env python3
"""A free database of its own for each agent that runs away from these machines, beside the config database of a profile.

  config_db_instance.py make <profile> --agent PROJECT:SCHEMA[:OWNER/REPO:ENVIRONMENT:NAME] [--agent ...]
        one browser sign-in for all of them, whose key is used once and goes with the run. It shows the account and what it holds, then
        makes each free project in the one organization of the profile's agents (`<Label> agents`, made with the first), its schema,
        and the login <schema>_agent, which opens that schema alone. The login's address goes straight into the GitHub environment and
        is kept nowhere else. It reads back that nothing else changed. Safe to run again: no sign-in for those
        it finished, and a new password.
  config_db_instance.py apply <profile> <project>      run the SQL from stdin as the owner (the agent's tables, in its schema)

It takes over an empty project of that name, and stops before it makes anything when one is in use, when the address signed in is none of the profile's, or when its two free projects are in use.
Guide: references/config-database.md, "A database of its own for one agent".
"""
# mainstream: Supabase Management API, https://supabase.com/docs/reference/api/introduction; GitHub CLI, https://cli.github.com/manual/gh_secret_set
import argparse
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import boundaries  # noqa: E402
import config_db as db  # noqa: E402
import config_db_account as account  # noqa: E402
import config_db_setup as st  # noqa: E402

Stop = account.Stop
FREE = 2  # active free projects of one person, https://supabase.com/docs/guides/platform/billing-on-supabase
AGENT = re.compile(r"([a-z][a-z0-9-]{2,50}):([a-z][a-z0-9]{1,20})(?::([\w.-]+/[\w.-]+):([\w.-]+):([A-Z][A-Z0-9_]*))?")
MARK = "made by config_db_instance.py"
REGION = "us-east-1"  # where GitHub's machines are
THEIRS = ("public", "config", "auth", "storage", "vault", "extensions", "realtime", "graphql", "cron", "net", "supabase_functions")


def kept(profile, project):
    """The owner's connection, in the private folder beside the config database's own (mode 600)."""
    return db.files() / f"{profile}-{project}.instance"


def owner_of(profile, project, schema=""):
    """(section, owner, password) as this machine keeps them, or None. One project serves one agent, so another schema is refused."""
    try:
        row = json.loads(kept(profile, project).read_text(encoding="utf-8"))
    except OSError:
        return None
    if schema and row["schema"] != schema:
        raise Stop(f"{project} belongs to the schema {row['schema']}, not {schema}: each agent has a project of its own")
    return row["section"], row["owner"], row["password"]


def signed_in(word, profile):
    """The address of the sign-in, which must be one of the profile's (`emails` in the identity file): never another profile's account."""
    mail = str(account.api(word, "GET", "/v1/profile").get("primary_email") or "").casefold()
    if mail not in [str(m).casefold() for m in boundaries.profiles()[profile].get("emails") or []]:
        raise Stop(f"{mail or 'this sign-in'} is no address of {profile}. Nothing was made. Sign in with one of that profile")
    return mail


def free_in_use(word, mail, projects):
    """Names of the active projects that take a free place of this person: in free organizations where they are Owner or Administrator."""
    counted = set()
    for org in account.api(word, "GET", "/v1/organizations"):
        path = f"/v1/organizations/{org['slug']}"
        role = next((m.get("role_name", "") for m in account.api(word, "GET", path + "/members") if str(m.get("email") or "").casefold() == mail), "Owner")
        if account.api(word, "GET", path).get("plan") == "free" and not role.startswith(("Developer", "Read")):
            counted |= {org["slug"], org.get("id")}
    return [p["name"] for p in projects if p.get("status") not in ("REMOVED", "INACTIVE")
            and (p.get("organization_slug") or p.get("organization_id")) in counted]


def held(word):
    """What the account holds, for the look before and after: ({project id: (name, organization)}, {organization: name})."""
    return ({account.ident(p): (p["name"], p.get("organization_slug") or p.get("organization_id"))
             for p in account.api(word, "GET", "/v1/projects") if p.get("status") != "REMOVED"},
            {o["slug"]: o["name"] for o in account.api(word, "GET", "/v1/organizations")})


def used_by(word, ref, schema):
    """What stands in a project that was there before: tables of anybody but this agent, people who sign in, files, secrets, jobs. Its names, or []."""
    names = [r["name"] for r in account.sql(word, ref, """select n.nspname || '.' || c.relname as name from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where c.relkind in ('r', 'p', 'm', 'f', 'v') and n.nspname !~ '^(pg_|_?realtime$|information_schema$)' and n.nspname <> all (string_to_array($1, ','))
        and coalesce(obj_description(n.oid, 'pg_namespace'), '') <> $2
        union all select 'the login ' || rolname from pg_roles where rolname = $3 || '_agent'
          and coalesce(obj_description(to_regnamespace($3), 'pg_namespace'), '') <> $2 order by 1 limit 5""", ",".join(THEIRS[2:]), MARK, schema)]
    for table in ("auth.users", "storage.buckets", "vault.secrets", "cron.job"):
        if account.sql(word, ref, "select to_regclass($1)::text as name", table)[0]["name"] and account.sql(word, ref, f"select 1 as name from {table} limit 1"):
            names.append(table)
    return names + [f"the function {row.get('name')}" for row in account.api(word, "GET", f"/v1/projects/{ref}/functions") or []]


def make_projects(profile, wanted):
    """Makes the missing projects ({name: schema}) with one sign-in, and takes over an empty one of that name. Returns those that found no free place."""
    word = account.browser_key(profile)
    mail = signed_in(word, profile)
    projects, orgs = held(word)
    names = [n for n, _ in projects.values()]
    print(f"signed in as {mail}; it holds {len(orgs)} organizations: {', '.join(orgs.values()) or 'none'}; {len(projects)} projects: "
          f"{', '.join(names) or 'none'}", flush=True)
    home = f"{boundaries.profiles()[profile].get('label') or profile.title()} agents"
    there = {name: (ref, orgs.get(org)) for ref, (name, org) in projects.items() if name in wanted}
    if twice := [name for name in wanted if names.count(name) > 1]:
        raise Stop(f"{', '.join(twice)} exists twice in this account: delete the one that is not meant. Nothing was made or changed")
    if strange := [name for name, (_, org) in there.items() if org != home]:
        raise Stop(f"{', '.join(strange)} exists already, outside {home}. Nothing was made or changed")
    if any(title == home and account.api(word, "GET", f"/v1/organizations/{slug}").get("plan") != "free" for slug, title in orgs.items()):
        raise Stop(f"{home} is not on the free plan. Nothing was made or changed")
    for name, (ref, _) in there.items():
        if (state := account.api(word, "GET", f"/v1/projects/{ref}")["status"]) in ("INACTIVE", "PAUSING", "PAUSE_FAILED", "RESTORING"):
            raise Stop(f"{name} exists already and is {state.lower()}: restore it in the dashboard first. Nothing was made or changed")
    for name, (ref, _) in there.items():  # its owner gets a new password below, so nothing of anybody may stand in it
        account.awake(word, ref)
        if full := used_by(word, ref, wanted[name]):
            raise Stop(f"{name} exists already and is in use ({', '.join(full)}). Nothing was made or changed")
    new = [name for name in wanted if name not in there]
    used = free_in_use(word, mail, account.api(word, "GET", "/v1/projects")) if new else []
    left_out = new[max(0, FREE - len(used)):]
    if new and left_out == new:
        raise Stop(f"no free place at {mail}: {', '.join(used)} are active on the free plan, and one person has {FREE}. Nothing was made. "
                   "Run this again and sign in with another address of the profile")
    mine = {}
    for name in wanted:
        if name not in left_out:
            mine[name] = there[name][0] if name in there else account.ident(account.new_project(word, profile, "", REGION, agents=home, name=name))
    after, more = held(word)
    changed = {k: v for k, v in after.items() if k not in mine.values()} != {k: v for k, v in projects.items() if k not in mine.values()} \
        or any(more.get(k) != v for k, v in orgs.items())
    st.orchestrator_log.signal("agent-database", others_changed=int(changed))
    print("ATTENTION: something else in this account changed at the same time" if changed else
          f"read back: the {len(projects)} projects and {len(orgs)} organizations from before are as they were; "
          f"now in {home}: {', '.join(mine)}", flush=True)
    for name, ref in mine.items():
        account.awake(word, ref)
        section, owner = account.address(word, ref)
        section.update(sslmode="verify-full", sslrootcert=account.certificate(f"{profile}-{name}"))
        password, end = account.new_password(word, ref), time.monotonic() + 90
        db.files().mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_file.write_text(kept(profile, name), json.dumps({"schema": wanted[name], "section": section, "owner": owner, "password": password}), mode=0o600)
        while True:  # the pooler learns a new password a moment later
            try:
                st.as_owner(section, owner, password, "select 1")
                break
            except Stop:
                if time.monotonic() > end:
                    raise
                time.sleep(3)
    return left_out


def rights(name, verifier):
    """The schema and the one login. What the owner makes in the schema later is open to it as well; nothing else is."""
    bot = f"{name}_agent"
    return f"""
create schema if not exists {name};
comment on schema {name} is '{MARK}';
revoke all on schema public from public;
do $$ begin
  if not exists (select from pg_roles where rolname = '{bot}') then create role {bot}; end if;
end $$;
alter role {bot} with login noinherit nocreatedb nocreaterole connection limit 5 password '{verifier}';
alter role {bot} set statement_timeout = '10s';
alter role {bot} set search_path = {name};
grant usage on schema {name} to {bot};
grant select, insert, update, delete on all tables in schema {name} to {bot};
grant usage on all sequences in schema {name} to {bot};
alter default privileges in schema {name} grant select, insert, update, delete on tables to {bot};
alter default privileges in schema {name} grant usage on sequences to {bot};
"""


def open_to(profile, project, schema, repo, environment, secret):
    """The schema, the login with a new password, and its address into the GitHub environment."""
    section, owner, password = owner_of(profile, project)
    fresh = secrets.token_urlsafe(32)
    st.as_owner(section, owner, password, rights(schema, st.scram(fresh)))
    if not repo:
        return f"{project}: ready; {schema}_agent opens the schema {schema} alone. No GitHub environment named, so nobody has its password yet"
    login = urllib.parse.quote(st.full_name(f"{schema}_agent", owner))
    url = f"postgresql://{login}:{fresh}@{section['host']}:{section['port']}/{section['dbname']}?sslmode={section['sslmode']}"
    done = subprocess.run(["gh", "secret", "set", secret, "--env", environment, "--repo", repo], input=url, capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise Stop(f"{project}: ready, but GitHub took no secret for {environment}: {' '.join(done.stderr.replace(fresh, '***').split())[:300]}. "
                   "Run this again, no sign-in is needed")
    return f"{project}: ready; {schema}_agent opens the schema {schema} alone, and its address is the secret {secret} in {environment}, nowhere else"


def make(args):
    wanted = {}
    for text in args.agent:
        found = AGENT.fullmatch(text)
        if not found or found[1].startswith(account.NAME) or found[2] in THEIRS or found[2].startswith("pg"):
            raise Stop(f"--agent is PROJECT:SCHEMA:OWNER/REPO:ENVIRONMENT:NAME, in small letters but the last; no {account.NAME} project and none of Supabase's schemas: {text}")
        wanted[found[1]] = found.groups()[1:]
    missing = {name: rest[0] for name, rest in wanted.items() if not owner_of(args.profile, name, rest[0])}
    left_out = make_projects(args.profile, missing) if missing else []
    failed = [f"{name}: NOT made, no free place left at this address" for name in left_out]
    for name, rest in wanted.items():
        if name not in left_out:
            try:
                print(open_to(args.profile, name, *rest), flush=True)
            except (Stop, OSError, subprocess.TimeoutExpired) as why:  # one agent's fault never costs the other its database
                failed.append(str(why))
    for line in failed:
        print(f"config-db: {line}", file=sys.stderr)
    return 1 if failed else 0


def apply(args):
    who = owner_of(args.profile, args.project)
    if not who:
        raise Stop(f"no owner's password for {args.project} here: run `make` first")
    print(st.as_owner(*who, sys.stdin.read()))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("make")
    one.add_argument("profile")
    one.add_argument("--agent", action="append", required=True)
    one = commands.add_parser("apply")
    one.add_argument("profile")
    one.add_argument("project")
    args = parser.parse_args(argv)
    try:
        if args.profile not in boundaries.profiles():
            raise Stop(f"no profile {args.profile} (bin/boundaries.py list)")
        if args.profile not in st.own_folder():
            raise Stop(f"this folder belongs to {', '.join(st.own_folder())}: a database of {args.profile} is not opened from here")
        return make(args) if args.command == "make" else apply(args)
    except (Stop, db.Away, db.Refused, OSError, subprocess.TimeoutExpired) as why:
        print(f"config-db: {why}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
