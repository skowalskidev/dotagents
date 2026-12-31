#!/usr/bin/env python3
"""Every login of this machine that ends by itself, with its date, so that a person renews all that end soon in one sitting.

  login_ends.py list [--json]   what ends and when: each Claude Code login, this machine's keys to the tailnet and to the config database,
                                and each service key of the connector registry whose end is known or that is gone from its file

A Claude Code login ends on its day however much it is used ("Using Claude Code doesn't extend the login",
https://code.claude.com/docs/en/authentication#check-when-a-stored-login-ends); the page names no length, ours of December 2026 last about four weeks.
A login that renews itself while it is used (Codex) and one without an end (`gh`) are not here.
No key and no address is read or shown. Exit 0 it was read; 1 one of them could not be read.
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import boundaries  # noqa: E402
import quota_resume  # noqa: E402

MACS_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def answer(argv, env=None):
    done = subprocess.run(argv, capture_output=True, text=True, timeout=20, env=env, stdin=subprocess.DEVNULL)
    return json.loads(done.stdout)


OUT = {"claude": "Claude Code on ", "codex": "Codex on "}  # how bin/agent_runtime.py begins the line of a login that is gone
_read = {}


def signed_out(now=None):
    """{machine: {"claude", "codex"}} with a login that has ended, from the health pass of the last 3 hours. Nothing read is nothing known."""
    path = Path(os.environ.get("AGENT_MACHINE_HEALTH_STATE") or Path.home() / ".agents/state/machine-health") / "latest.json"
    now = time.time() if now is None else now
    try:
        stamp = (str(path), path.stat().st_mtime_ns)
        if stamp not in _read:
            rows = json.loads(path.read_text())
            _read.clear()
            _read[stamp] = {name: (row.get("at") or 0, {agent for agent, start in OUT.items() for line in (row.get("auth") or {}).get("alerts") or []
                                                        if str(line).startswith(start) and "logged out" in str(line)})
                            for name, row in rows.items() if isinstance(row, dict)}
        return {name: agents for name, (at, agents) in _read[stamp].items() if agents and now - at < 3 * 3600}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def earliest(ends):
    """Claude Code gives the end as two dates, three days apart ("Sign-in ends: between 2026-11-20 and 2026-11-23", the page above), and only
    the later one as `loginExpiresAt`. The earlier one counts here: from that day on the login can be gone."""
    try:
        return (datetime.datetime.fromisoformat(ends.replace("Z", "+00:00")) - datetime.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (AttributeError, ValueError):
        return ends


def claude_logins():
    """One row for each login home that exists here. The default home is read without its variable: named, it is another login."""
    clean = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")}
    homes = [("", "default")] + [(str(Path(h).expanduser()), h) for h in boundaries.claude_homes()]
    for home, name in homes:
        if home and not os.path.isdir(home):
            continue
        got = answer(["claude", "auth", "status", "--json"], {**clean, "CLAUDE_CONFIG_DIR": home} if home else clean)
        ends = earliest(got.get("loginExpiresAt")) if got.get("loggedIn") else None
        identity = quota_resume.login_fields(got)
        plan = ' (' + quota_resume.login_label(identity) + ')' if quota_resume.split_login(identity['account'], home) else ''
        yield {"what": f"Claude Code login {name}{plan}", "ends": ends, "renew": "bin/claude_login.py open",
               **{k: v for k, v in identity.items() if k != 'account'},
               **({} if ends else {"now": "no end date given" if got.get("loggedIn") else "not signed in"})}


def tailscale():
    return shutil.which("tailscale") or (MACS_APP if os.access(MACS_APP, os.X_OK) else "")


def tailnet():
    """One row for each Tailscale program here: a Mac can run the app and Homebrew's beside each other, each with its own key."""
    for tool in dict.fromkeys(filter(None, (shutil.which("tailscale"), MACS_APP if os.access(MACS_APP, os.X_OK) else ""))):
        got = answer([tool, "status", "--json"])
        on = got.get("BackendState", "Running") == "Running"
        yield {"what": f"this machine's key to the tailnet ({'app' if tool == MACS_APP else 'command line'})", "ends": got["Self"].get("KeyExpiry") if on else None,
               "renew": "on an agent machine dotfiles/set-up-once.py ends this for good; on your own computer sign in again",
               **({} if on else {"now": "not signed in"})}


def key_file(profile):
    """Where the sitting keeps the day this machine's database key ends; the service does not tell it to the key itself."""
    return Path.home() / ".config/agents/config-db" / f"{profile}.ends"


def database_keys():
    for profile in boundaries.profiles():
        if key_file(profile).exists():
            end = key_file(profile).read_text().strip()
            yield {"what": f"this machine's key to the config database {profile}", "ends": f"{end}T00:00:00Z" if end else None, "renew": f"bin/config_db_setup.py key {profile}"}


def service_keys():
    """31 Dec 2026: a test key was removed after a test, and the human heard of it when the next test stood still."""
    import connector_registry
    for key in connector_registry.local_keys():
        if key["ends"] or key["worked"] and not key["here"]:
            yield {"what": f"key {key['name']}", "ends": key["ends"] or None, "renew": "bin/set_secret.py --missing",
                   **({} if key["here"] else {"now": f"gone from {str(key['path']).replace(str(Path.home()), '~')}"})}


def rows():
    """(what was read, what was not)."""
    import connector_registry
    found, lost = [], []
    for name, read in (("claude", claude_logins), ("tailscale", tailnet), ("database", database_keys), ("keys", service_keys)):
        try:
            found += read()
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired, connector_registry.RegistryError) as why:
            lost.append(f"{name}: {type(why).__name__}")
    return found, lost


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["list"])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    found, lost = rows()
    if args.json:
        print(json.dumps({"logins": found, "lost": lost}))
    else:
        for row in sorted(found, key=lambda r: r["ends"] or "9999"):
            print(f"{(row['ends'] or '')[:10] or row.get('now') or 'no end'}  {row['what']}  ({row['renew']})")
        for name in lost:
            print(f"not read: {name}", file=sys.stderr)
    return 1 if lost else 0


if __name__ == "__main__":
    sys.exit(main())
