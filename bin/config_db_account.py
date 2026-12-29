#!/usr/bin/env python3
"""What the key of a Supabase account opens, for bin/config_db_setup.py: the config project itself (found, made, woken up, its owner's
password renewed) and the one entry in its Vault, the database's own connection, with which a second machine gets in without locking
the first one out. One browser sign-in gives the key; from then on no human types anything.

The key and the connection travel in the request's body or header over TLS, never on a command line or a screen.
"""
# mainstream: Supabase Management API + Vault, https://supabase.com/docs/reference/api/introduction, https://supabase.com/docs/guides/database/vault
import getpass
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import boundaries  # noqa: E402
import config_db as db  # noqa: E402

CA_URL = "https://supabase-downloads.s3-ap-southeast-1.amazonaws.com/prod/ssl/prod-ca-2021.crt"  # the file the dashboard hands out
NAME = "dotagents"  # a project is called <repository>-<profile>, its organization by its one owner (org_name)
READY_S = 420


class Stop(Exception):
    pass


def supabase():
    tool = os.environ.get("CONFIG_DB_SUPABASE") or shutil.which("supabase")
    if not tool:
        raise Stop("the Supabase CLI is not installed (https://supabase.com/docs/guides/cli/getting-started)")
    return tool


# --- the key ----------------------------------------------------------------------------------------------------------

def key_file(profile):
    return db.files() / f"{profile}.key"


def key(profile):
    try:
        return key_file(profile).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def keep_key(profile, word):
    db.files().mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_file.write_text(key_file(profile), word + "\n", mode=0o600)


def browser_key(profile):
    """The key of the CLI's own browser sign-in, stored nowhere: it works in a folder of its own, so another account's sign-in here stays."""
    if not sys.stdin.isatty():
        raise Stop(f"no key for {profile} yet: run this once in a terminal, it opens a browser page to sign in")
    print(f"config-db: a browser page opens. Sign in to the Supabase account of {profile}, then type here the code it shows. If that account lives in "
          "another Chrome profile, copy the link below into a window of that profile.", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "SUPABASE_NO_KEYRING": "1", "SUPABASE_HOME": tmp, "DO_NOT_TRACK": "1"}
        env.pop("SUPABASE_ACCESS_TOKEN", None)
        subprocess.run([supabase(), "login", "--agent", "no", "--name", f"{NAME}-{profile}-{os.uname().nodename.split('.')[0]}"], env=env)
        try:
            return (Path(tmp) / "access-token").read_text(encoding="utf-8").strip()
        except OSError:
            raise Stop("the sign-in gave no key: run this again")


def sign_in(profile):
    word = browser_key(profile)
    keep_key(profile, word)
    return word


def api(word, method, path, body=None):
    base = os.environ.get("CONFIG_DB_API", "https://api.supabase.com")
    ask = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + word, "Content-Type": "application/json", "User-Agent": NAME})
    try:
        with urllib.request.urlopen(ask, timeout=60) as answer:
            text = answer.read()
    except urllib.error.HTTPError as why:
        try:
            said = str(json.loads(why.read()).get("message"))
        except (ValueError, AttributeError):
            said = why.reason
        hint = "; the key no longer works, delete its file and sign in again" if why.code == 401 else ""
        raise Stop(f"Supabase answered {why.code} to {method} {path.split('?')[0]}: {said[:200]}{hint}")
    except OSError as why:
        raise Stop(f"Supabase is not reachable: {type(why).__name__}")
    return json.loads(text) if text.strip() else None


def sql(word, ref, query, *values):
    """The rows of one statement, run as the owner. Values go beside the text, so they are in no log of statements."""
    return api(word, "POST", f"/v1/projects/{ref}/database/query", {"query": query, "parameters": list(values)}) or []


# --- the project ------------------------------------------------------------------------------------------------------

def org_name(profile):
    """`Ann's Acme dotagents`: whose it is and what for, so nobody takes it for a tool of the company."""
    label = (boundaries.profiles().get(profile) or {}).get("label") or profile.title()
    return f"{getpass.getuser().title()}'s {label} {NAME}"


def alone(word, org):
    """Stops when anybody but the owner is in the organization: the project is one person's private record, not the company's tool."""
    others = len(api(word, "GET", f"/v1/organizations/{org}/members")) - 1
    if others > 0:
        raise Stop(f"{others} other people are members of the organization that holds it: move the project to one of your own "
                   "(project settings, Transfer project)")


def new_project(word, profile, org, region, agents="", name=""):
    """In an organization of its own, never in one that is there for work: a company's organization shows it to every member.
    `agents` names the one that holds the databases of agents that run elsewhere, which may have other members, and `name` the project."""
    title, name = agents or org_name(profile), name or f"{NAME}-{profile}"
    orgs = [o for o in api(word, "GET", "/v1/organizations") if (org or title) in (o["slug"], o["name"])]
    if org and not orgs:
        raise Stop(f"this account has no organization {org}")
    home = orgs[0] if orgs else api(word, "POST", "/v1/organizations", {"name": title})
    if not agents:
        alone(word, home["slug"])
    if api(word, "GET", f"/v1/organizations/{home['slug']}").get("plan") != "free":
        raise Stop(f"a project in {home['name']} costs money each month: name a free organization with --org, or make the project "
                   "yourself and name it with --project")
    print(f"config-db: making the project {name} in {home['name']}, about 2 minutes", flush=True)
    return api(word, "POST", "/v1/projects", {"name": name, "organization_slug": home["slug"], "db_pass": secrets.token_urlsafe(32),
                                             "region_selection": {"type": "specific", "code": region}})


def ident(row):
    return row.get("ref") or row["id"]


def project(word, profile, ref="", named="", org="", region="ap-southeast-1"):
    """The project's id: the one this machine knows, the one named, the only one called dotagents..., else a new one."""
    there = [p for p in api(word, "GET", "/v1/projects") if p.get("status") != "REMOVED"]
    if ref or named:
        found = [p for p in there if (ref or named) in (ident(p), p["name"])]
        if len(found) != 1:
            raise Stop(f"this account has no project {ref or named}: sign in to the account that owns it (delete {key_file(profile)} first)")
    else:
        ours = [p for p in there if p["name"].startswith(NAME)]
        found = [p for p in ours if p["name"] == f"{NAME}-{profile}"] or ours
        if len(found) > 1:
            raise Stop(f"--project picks one of {', '.join(p['name'] for p in found)}")
        found = found or [new_project(word, profile, org, region)]
    if not found[0]["name"].startswith(NAME):
        api(word, "PATCH", f"/v1/projects/{ident(found[0])}", {"name": f"{NAME}-{profile}"})  # so that a new machine finds it
    awake(word, ident(found[0]))
    return ident(found[0])


def awake(word, ref, wait=True):
    """True when it had to be woken: Supabase pauses a free project after a quiet week, and its data stays."""
    path, woken, end = f"/v1/projects/{ref}", False, time.monotonic() + READY_S
    while (state := api(word, "GET", path)["status"]) != "ACTIVE_HEALTHY":
        if state == "INACTIVE" and not woken:
            api(word, "POST", path + "/restore", {})
            woken = True
        if not wait:
            break
        if time.monotonic() > end:
            raise Stop(f"the project is still {state} after {READY_S // 60} minutes: run this again later")
        time.sleep(5)
    return woken


def address(word, ref):
    """The section of pg_service.conf: Supabase's shared pooler, one connection per transaction."""
    rows = api(word, "GET", f"/v1/projects/{ref}/config/database/pooler")
    row = next((r for r in rows if r.get("database_type", "PRIMARY") == "PRIMARY"), rows[0])
    return {"host": row["db_host"], "port": "6543", "dbname": row["db_name"]}, f"postgres.{ref}"


def certificate(profile, text=""):
    if not text:
        with urllib.request.urlopen(CA_URL, timeout=30) as answer:
            text = answer.read().decode()
    if "BEGIN CERTIFICATE" not in text:
        raise Stop("no certificate came back")
    path = db.files() / f"{profile}-ca.crt"
    db.files().mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_file.write_text(path, text, mode=0o600)
    return str(path)


def new_password(word, ref):
    """A new password for the owner. The one before it stops working, so only where nobody has it."""
    fresh = secrets.token_urlsafe(32)
    api(word, "PATCH", f"/v1/projects/{ref}/database/password", {"password": fresh})
    return fresh


# --- the connection in the Vault --------------------------------------------------------------------------------------

CONNECTION = "agents/connection"


def connection(word, ref):
    """What another machine set up, as text, or ''."""
    rows = sql(word, ref, "select decrypted_secret as value from vault.decrypted_secrets where name = $1", CONNECTION)
    return rows[0]["value"] if rows else ""


def put_connection(word, ref, value):
    """True when it was new or changed."""
    there = connection(word, ref)
    if there == value:
        return False
    if there:
        sql(word, ref, "select vault.update_secret(id, $1) as id from vault.secrets where name = $2", value, CONNECTION)
    else:
        sql(word, ref, "select vault.create_secret($1, $2, 'kept by bin/config_db_setup.py') as id", value, CONNECTION)
    return True
