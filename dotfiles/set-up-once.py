#!/usr/bin/env python3
"""The human's one sitting: the few steps only a person can do, asked for once, so that no agent ever waits for them again.

  set-up-once.py           do what is still missing, one step after the other, then check all of it
  set-up-once.py --check   only say what is missing; changes no setting, asks nothing
  set-up-once.py --looser  switch on looser guards that agents built and tested; never part of the sitting, nothing waits for it

Steps: each agent machine gives its own user `sudo` without a password and keeps its key to the tailnet for good and may start no connection to the human's other devices (machines
that only do agents' work, never this one) and gets one login for the shared work database, and each config database gets a key for its own project alone.
Only what a person alone can do stands here. A guard is no question: it stays as it is, and agents may not loosen one
(bin/nightly_landing.py). Whatever has a best answer by KPIS.md the agents take themselves.
Each step is one thing to paste or type here; this program does the rest. Run it in a terminal of your own: it stops when
nobody sits there. The password goes straight to `sudo`, the database token to the hidden prompt of bin/config_db_setup.py;
the one-day key of Tailscale stays in memory until the end. Safe to run again. Guide: README.md, One sitting
"""
# mainstream: a drop-in under /etc/sudoers.d checked by visudo, as cloud-init writes it, https://docs.cloud-init.io/en/latest/reference/examples.html
import argparse
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
import boundaries  # noqa: E402
import config_db_setup as database  # noqa: E402
import config_land_queue as queue  # noqa: E402
import login_ends  # noqa: E402
import machine_allocator  # noqa: E402
import machine_onboard  # noqa: E402
import nightly_landing  # noqa: E402

KEYS_PAGE = "https://login.tailscale.com/admin/settings/keys"
TAILNET = "https://api.tailscale.com/api/v2"  # its description: https://tailscale.com/api
TAG = "tag:agent"
# The human's own devices reach everything; an agent machine starts no connection to any other device. ssh and nodeAttrs are Tailscale's defaults.
RULES = """{
  "tagOwners": {"tag:agent": ["autogroup:admin"]},
  "acls": [{"action": "accept", "src": ["autogroup:member"], "dst": ["*:*"]}],
  "ssh": [{"action": "check", "src": ["autogroup:member"], "dst": ["autogroup:self"], "users": ["autogroup:nonroot", "root"]}],
  "nodeAttrs": [{"target": ["autogroup:member"], "attr": ["funnel"]}]
}"""
RIGHTS = ("set -eu\nsudo -v || { echo 'nothing changed: that was not the password of this machine'; exit 1; }\nsudo bash -c 'set -eu; u=$1\n"
          + machine_onboard.RIGHTS + "' - \"$(id -un)\"\nsudo -k; sudo -n true")
# perl stops the try, and not `timeout`, which a Mac does not have: a program that its alarm ends answers 142.
TRY = r"""for a in %s; do ( t=$(LC_ALL=C perl -e 'alarm 5; exec @ARGV' bash -c "</dev/tcp/$a/${PORT:-22}" 2>&1); case "$?:$t" in 0:*|*refused*) echo OPEN $a;; 142:*) echo SHUT $a;; *) echo UNCLEAR $a;; esac ) & done; wait"""


def ssh(machine, command, tty=False, send=None):
    argv = machine_allocator.ssh_argv(machine)
    if tty:
        return subprocess.run([a.replace("BatchMode=yes", "BatchMode=no") for a in argv[:-1]] + ["-t", argv[-1], command])
    return subprocess.run([*argv, command], capture_output=True, text=True, timeout=30, input=send or "")


def workers():
    """Every agent machine, a new one too: it is ready only after these steps."""
    return [m for m in machine_allocator.read_registry()["machines"] if not m.get("local") and m.get("ssh") and m.get("state") in ("ready", "setup")]


def rights_missing(machine):
    done = ssh(machine, "sudo -n true")
    if done.returncode == 255:
        return "the machine does not answer"
    return "" if not done.returncode else "sudo asks for a password there"


def settle(test, tries=10):
    """A change of the tailnet reaches a machine within seconds: looks again until it is there."""
    while tries and missing(test):
        tries -= 1
        time.sleep(3)


def give_rights(machine):
    print(f"After this every agent on {machine['name']} can change that whole machine without you, and use the keys that lie there.\n"
          f"To undo it: delete /etc/sudoers.d/90-agent-all there.\nYour part: type the password of {machine['name']}.")
    ssh(machine, RIGHTS, tty=True)


def key_end(machine):
    """The date this machine's key to the tailnet ends, or ''."""
    done = ssh(machine, "tailscale status --json")
    if done.returncode:
        raise ValueError("tailscale does not answer")
    return (json.loads(done.stdout)["Self"].get("KeyExpiry") or "")[:10]


def key_ends(machine):
    end = key_end(machine)
    return f"its key ends on {end}" if end else ""


HELD = {}  # the pasted key of this sitting and what became of the rules; never written down


def tailnet(method, path, body=None, **headers):
    """One call to Tailscale with the pasted key: (status, answer, its mark)."""
    ask = urllib.request.Request(TAILNET + path, method=method, data=None if body is None else body.encode(),
                                 headers={"Authorization": f"Bearer {HELD['key']}", "Accept": "application/json", "Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(ask, timeout=30) as answer:
            return answer.status, json.loads(answer.read() or b"null"), answer.headers.get("ETag") or ""
    except urllib.error.HTTPError as why:
        return why.code, None, ""


def tailnet_key():
    """Asks once for the key that does every step of the tailnet. Without one these steps wait for the next sitting."""
    if "key" not in HELD:
        HELD["key"] = "not asked yet"  # an empty one was skipped and is not asked for again
        print("Your part, once for all steps of Tailscale:\n"
              "  1. On the page that opens: Generate access token, description dotagents-set-up, 1 day, copy it.\n"
              f"  2. Paste it here. Enter alone skips.\n{KEYS_PAGE}\n"
              "It is used for these steps, not saved, and deletes itself at the end.")
        webbrowser.open(KEYS_PAGE)
    while not HELD.get("works"):
        HELD["key"] = HELD.get("key") and getpass.getpass("Paste (it stays hidden): ").strip()
        if not HELD["key"]:
            return False
        code = tailnet("GET", "/tailnet/-/acl")[0]
        HELD["works"] = code == 200
        if code != 200:
            print(f"Tailscale did not take it ({code}). Copy the whole token and paste it again.")
    return True


def own_rules(have):
    """The parts of the policy that the human wrote. Tailscale's own text is known by what it says: its mark `ts-default` was
    refused for a text nobody had changed (27 Dec 2026)."""
    ours, open_to_all = json.loads(RULES), ([{"src": ["*"], "dst": ["*"], "ip": ["*"]}], [{"action": "accept", "src": ["*"], "dst": ["*:*"]}])
    plain = {"grants": open_to_all, "acls": open_to_all, "ssh": [ours["ssh"]], "nodeAttrs": [ours["nodeAttrs"]]}
    return [part for part, says in have.items() if says and says not in plain.get(part, ())]


def rules_in():
    """Puts the rules in, only over Tailscale's own text; rules of the human's own are never replaced."""
    if "rules" not in HELD:
        _, have, mark = tailnet("GET", "/tailnet/-/acl")
        ours = json.loads(RULES)
        HELD["rules"] = not have.get("grants") and have.get("acls") == ours["acls"] and TAG in (have.get("tagOwners") or {})
        own = [] if HELD["rules"] else own_rules(have)
        if own:
            print(f"Nothing was changed: you have rules of your own in Tailscale ({', '.join(own)}). No step for you, your agents put both together.")
        elif not HELD["rules"]:
            code = tailnet("POST", "/tailnet/-/acl", RULES, **{"If-Match": mark})[0]  # the mark: a change made meanwhile is never lost
            HELD["rules"] = code == 200
            if code != 200:
                print(f"Tailscale refused the rules ({code}). Nothing was changed.")
    return HELD["rules"]


def forget_key():
    """The pasted key deletes itself, so the sitting leaves nothing behind in Tailscale."""
    if HELD.get("works"):
        listed = (tailnet("GET", "/tailnet/-/keys")[1] or {}).get("keys") or []
        own = [k["id"] for k in listed if f"-{k['id']}-" in HELD["key"]]
        gone = len(own) == 1 and tailnet("DELETE", f"/tailnet/-/keys/{own[0]}")[0] == 200
        print("The key of Tailscale deleted itself." if gone else "The key of Tailscale could not delete itself; it ends within a day.")
    HELD.clear()


def device(machine):
    return json.loads(ssh(machine, "tailscale status --json").stdout)["Self"]["ID"]


def stop_the_end(machine):
    if tailnet_key():
        code = tailnet("POST", f"/device/{device(machine)}/key", '{"keyExpiryDisabled": true}')[0]
        settle(lambda: key_ends(machine)) if code == 200 else print(f"Tailscale refused it ({code}).")


def devices():
    """{address: name} of every device of the tailnet that is on now, this computer first."""
    status = login_ends.answer([login_ends.tailscale(), "status", "--json"])
    return {p["TailscaleIPs"][0]: "this computer" if p is status["Self"] else p.get("DNSName", "").split(".")[0] or p["HostName"]
            for p in [status["Self"], *(status.get("Peer") or {}).values()] if p.get("Online") or p is status["Self"]}


def network():
    """The name of this computer's tailnet, as it ends every device's name there."""
    return login_ends.answer([login_ends.tailscale(), "status", "--json"])["Self"]["DNSName"].partition(".")[2]


def reaches_others(machine):
    """Why this machine may still start a connection to another of the human's devices, or ''. A refused connection reached the device;
    one that the rules stop gets no answer at all. A machine that somebody shares from a tailnet of their own takes no mark of ours: Tailscale
    lets it start no connection here (https://tailscale.com/kb/1084/sharing), and the try below shows it."""
    done = ssh(machine, "tailscale status --json")
    if done.returncode:
        raise ValueError("tailscale does not answer")
    own = json.loads(done.stdout)["Self"]
    if TAG not in (own.get("Tags") or []) and own.get("DNSName", "").partition(".")[2] in ("", network()):
        return f"it is not marked {TAG}, so it has the rights of your own devices"
    others = {a: name for a, name in devices().items() if a not in own["TailscaleIPs"]}
    said = ssh(machine, TRY % " ".join(others)).stdout
    found = dict(reversed(line.split()) for line in said.splitlines() if len(line.split()) == 2)
    still = [name for a, name in others.items() if found.get(a) == "OPEN"]
    if still:
        return f"it still reaches {', '.join(still)}: the rules are not in"
    if any(found.get(a) != "SHUT" for a in others):
        raise ValueError("a try gave no clear answer")
    return ""


def limit(machine):
    """Your own devices keep reaching everything. An agent machine reaches no other device; Tailscale's own SSH and public addresses end on it."""
    if tailnet_key() and rules_in():
        code = tailnet("POST", f"/device/{device(machine)}/tags", json.dumps({"tags": [TAG]}))[0]
        settle(lambda: reaches_others(machine)) if code == 200 else print(f"Tailscale refused it ({code}).")


def wide_key(profile):
    try:
        database.part_key(profile)
    except database.Wide as why:  # known since an earlier look, which part_key() does not repeat
        return str(why).removeprefix("NOT FINISHED: ").split(";")[0]
    except database.Skip:
        return ""
    except database.Stop as why:
        return str(why)
    return ""


def project_name(profile):
    try:
        return database.account.api(database.account.key(profile), "GET", f"/v1/projects/{database.ref_of(profile)}")["name"]
    except (database.Stop, KeyError, TypeError):
        return f"{database.account.NAME} (its page: https://supabase.com/dashboard/project/{database.ref_of(profile)})"  # a dead key can't read the name


def narrow_key(profile):
    print(f"Your part, in the Chrome window where you use Supabase for {profile}:\n"
          f"  1. Open {database.TOKENS} and make a new token named dotagents-config-{profile}, with the longest life.\n"
          f"  2. Give it one project alone: {project_name(profile)}\n"
          "  3. Read and write: Project settings, Database, Database config. Read: Connection pooling.\n"
          "  4. Copy it and paste it here.")
    webbrowser.open(database.TOKENS)
    subprocess.run([sys.executable, str(BIN / "config_db_setup.py"), "key", profile])
    if wide_key(profile):
        return  # the new key was not taken, so the old one stays
    login_ends.key_file(profile).parent.mkdir(parents=True, exist_ok=True)
    login_ends.key_file(profile).write_text("")  # no end known: the check of the databases says when it stops working
    place = f"~/.config/agents/config-db/{profile}.key"
    for m in workers():
        code = ssh(m, f"test -s {place}").returncode
        if not code:
            code = 1 if ssh(m, f"umask 077; cat > {place}.new && mv {place}.new {place}", send=database.account.key(profile)).returncode else 0
            print(f"{m['name']}: " + ("the new token could not be put there; your agents repair it." if code else "it has the new token too."))
        elif code == 255:
            print(f"{m['name']} does not answer: whether an old key lies there is not known.")


def by_hand():
    """([(branch, folder)] of the looser guards that are ready for the human, [the ones that agents still work on])."""
    ready, building, folder = [], [], ""
    for line in subprocess.run(["git", "-C", str(BIN), "worktree", "list", "--porcelain"], capture_output=True, text=True, check=True).stdout.splitlines():
        folder = line[9:] if line.startswith("worktree ") else folder
        branch = line.removeprefix("branch refs/heads/")
        if branch == line or not branch.startswith(queue.cb.PREFIX) or queue.entry_path(folder, branch).exists() or queue.cb.load(folder, branch).get("status") == "superseded":
            continue
        if words(folder) and nightly_landing.loosens(folder):
            why = "" if any(nightly_landing.LOOSENS.search(c) for c in words(folder)) else "no commit says what it lets through"
            why = why or queue.unchecked(folder)
            building.append(f"{branch}: {why}") if why else ready.append((branch, folder))
    return ready, building


def words(folder):
    """Every commit message of the branch that main does not have, oldest first."""
    log = subprocess.run(["git", "-C", folder, "log", "--no-merges", "--reverse", "--format=%B%x00", "refs/remotes/origin/main..HEAD"], capture_output=True, text=True, check=True).stdout
    return [c.strip() for c in log.split("\0") if c.strip()]


def ask_guards(waiting):
    """All looser guards in one question, a line or two each; every one was built and tested by agents. One word switches them all on."""
    shown = []
    for branch, folder in waiting:
        # The digest is taken before the words are shown: a commit that arrives after them is another change, and the queue refuses it.
        diff = subprocess.run([sys.executable, f"{folder}/bin/config-land-check.py", "--root", folder, "--diff"], capture_output=True, text=True).stdout
        digest = next(iter(re.findall(r"diff-sha256: ([0-9a-f]{64})", diff)), "")
        if digest:
            shown.append((branch, folder, digest))
            passes = dict.fromkeys(l.removeprefix("Lets through: ") for c in words(folder) for l in c.splitlines() if l.startswith("Lets through: "))
            print(f"  {len(shown)}. " + "\n     ".join(passes))
        else:
            print(f"  {branch}: its text can't be read. Your agents repair it.")
    if not shown:
        return
    print("All are tested. Your agents can switch each off again, and may not switch one on.")
    numbers = [str(n) for n in range(1, len(shown) + 1)]
    while True:
        said = input("Type yes for all, the numbers of those you do not want (the rest goes on), or Enter to decide later: ").strip().lower()
        no = re.split(r"[\s,]+", said) if said not in ("", "yes") else []
        if set(no) <= set(numbers):
            break
        print("That is neither yes nor numbers from the list.")
    for number, (branch, folder, digest) in zip(numbers, shown) if said else ():
        if number in no:
            queue.cb.save(folder, branch, dict(queue.cb.load(folder, branch), status="superseded", note="the human said no in set-up-once.py"))
            continue
        done = subprocess.run([sys.executable, str(BIN / "config_land_queue.py"), "--root", folder, "enqueue", "--reviewed", digest], capture_output=True, text=True)
        if done.returncode:  # kept where its builder looks, so the yes is asked again only after the repair
            queue.cb.block(folder, branch, "", f"the human said yes, the queue refused: {(done.stderr or done.stdout).strip()[-400:]}", by="marshal")
        print(f"  {number}: " + ("it could not go live yet. The reason is saved for your agents; they come back with it." if done.returncode else "goes live by itself after its last test."))


def timer(machine):
    done = ssh(machine, "python3 ~/.agents/bin/session-reaper.py timer-state")
    got = json.loads(done.stdout)
    return "" if got["state"] in ("running", "skip") else f"the hourly cleanup is off: {got['why']}"


def no_database(machine, profile):
    done = ssh(machine, f"python3 ~/.agents/bin/config_db_setup.py check {profile}")
    if done.returncode == 255:
        return "the machine does not answer"
    return "" if f"PASS  {profile}: each login connects" in done.stdout else "its agents can't reach the shared work database"


def database_login(machine, profile):
    """The worker's login alone: enough for its messages and tasks. The whole set of a machine of the human's own: config_db_setup.py own-logins."""
    name = re.sub("[^a-z0-9]", "", machine["name"].lower())[:16]
    print(f"This makes one login, worker_{name}, and puts it on {machine['name']}: its agents read and write the shared records of {profile} there.\n"
          "It does not put there: the login for your own typed words, the one that deletes old rows, the owner's password, the account's key.")
    if input("Your part: type yes. Enter alone leaves it for later: ").strip().lower() == "yes":
        database.own_logins(profile, name, machine["name"], ["worker"])


def github():
    done = subprocess.run(["gh", "api", "user", "--silent"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    return "" if not done.returncode else "agents can't use GitHub here"


def nothing():
    print("No step for you: your agents repair this.")


def steps():
    """[(name, what is missing or '', do it)]. The last ones are what agents asked a person for in the weeks before: each is tried without one."""
    out, known = [], boundaries.profiles()
    for m in workers():
        out.append((f"{m['name']}: agents may install what they need", lambda m=m: rights_missing(m), lambda m=m: give_rights(m)))
        out.append((f"{m['name']}: it can't reach your other devices by itself", lambda m=m: reaches_others(m), lambda m=m: limit(m)))
        out.append((f"{m['name']}: its key to the other machines never ends", lambda m=m: key_ends(m), lambda m=m: stop_the_end(m)))
        for p in known:  # only the databases of the work this machine takes
            if p in database.services() and known[p]["class"] in {s["boundary"] for s in m.get("subscriptions") or []}:
                out.append((f"{m['name']}: its agents share the database of {p}", lambda m=m, p=p: no_database(m, p), lambda m=m, p=p: database_login(m, p)))
    for profile in known:
        if profile in database.services():
            out.append((f"{profile}: the database key opens the config's project alone", lambda p=profile: wide_key(p), lambda p=profile: narrow_key(p)))
    out += [(f"{m['name']}: its hourly cleanup starts by itself", lambda m=m: timer(m), nothing) for m in workers()]
    return [*out, ("agents use GitHub without you", github, nothing)]


def missing(test):
    try:
        return test()
    except Exception as why:  # noqa: BLE001 - one step that can't be read never hides the others
        return f"not read: {type(why).__name__}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--looser", action="store_true")
    args = parser.parse_args(argv)
    if not args.check and (not sys.stdin.isatty() or nightly_landing.agent_here()):
        print("set-up-once: a person runs this in a terminal of their own", file=sys.stderr)
        return 2
    if args.looser and not args.check:
        ready = by_hand()[0]
        ask_guards(ready) if ready else print("No looser guard waits.")
        return 0
    todo = steps()
    print("Looking at every machine first. This takes up to a minute.", flush=True)
    if not args.check:
        left = [(name, test, do) for name, test, do in todo if missing(test)]
        try:
            for n, (name, test, do) in enumerate(left, 1):
                print(f"\n{n} of {len(left)}. {name}")
                try:
                    do()
                except Exception as failed:  # noqa: BLE001 - one step that breaks never ends the sitting
                    print(f"This step broke ({type(failed).__name__}: {str(failed)[:200]}); your agents repair it.")
                why = missing(test)
                print(f"Not done yet: {why}. Go on, and run this again later." if why else "Done.")
        finally:  # Ctrl+C too
            why = missing(forget_key)
            if why:
                print("The key of Tailscale could not delete itself; it ends within a day.")
        print("\nThe check:")
    failed = 0
    for name, test, _ in todo:
        why = missing(test)
        failed += bool(why)
        print(f"FAIL  {name}: {why}" if why else f"PASS  {name}")
    if args.check:
        for why in by_hand()[1]:
            print(f"      for the agents: {why}")
    print(f"set-up-once: {failed} left" if failed else "set-up-once: all done. What still needs you some day, with its date: bin/login_ends.py list")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nStopped. What is done stays done; run it again and it goes on with the rest.")
