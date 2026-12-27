#!/usr/bin/env python3
"""The human's one sitting: the few steps only a person can do, asked for once, so that no agent ever waits for them again.

  set-up-once.py           do what is still missing, one step after the other, then check all of it
  set-up-once.py --check   only say what is missing; changes no setting, asks nothing
  set-up-once.py --looser  switch on looser guards that agents built and tested; never part of the sitting, nothing waits for it

Steps: each agent machine gives its own user `sudo` without a password and keeps its key to the tailnet for good and may start no connection to the human's other devices (machines
that only do agents' work, never this one), and each config database gets a key for its own project alone.
Only what a person alone can do stands here. A guard is no question: it stays as it is, and agents may not loosen one
(bin/nightly_landing.py). Whatever has a best answer by KPIS.md the agents take themselves.
Run it in a terminal of your own: it stops when nobody sits there. Passwords and tokens go straight to `sudo` and to the
hidden prompt of bin/config_db_setup.py; this program never sees them. Safe to run again. Guide: README.md, One sitting
"""
# mainstream: a drop-in under /etc/sudoers.d checked by visudo, as cloud-init writes it, https://docs.cloud-init.io/en/latest/reference/examples.html
import argparse
import datetime
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import webbrowser

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
import boundaries  # noqa: E402
import config_db_setup as database  # noqa: E402
import config_land_queue as queue  # noqa: E402
import login_ends  # noqa: E402
import machine_allocator  # noqa: E402
import nightly_landing  # noqa: E402

MACHINES_PAGE = "https://login.tailscale.com/admin/machines"
RULES_PAGE = "https://login.tailscale.com/admin/acls/file"
TAG = "tag:agent"
# The human's own devices reach everything; an agent machine starts no connection to any other device. ssh and nodeAttrs are Tailscale's defaults.
RULES = """{
  "tagOwners": {"tag:agent": ["autogroup:admin"]},
  "acls": [{"action": "accept", "src": ["autogroup:member"], "dst": ["*:*"]}],
  "ssh": [{"action": "check", "src": ["autogroup:member"], "dst": ["autogroup:self"], "users": ["autogroup:nonroot", "root"]}],
  "nodeAttrs": [{"target": ["autogroup:member"], "attr": ["funnel"]}]
}"""
# The file counts only once visudo has read it; a wrong one is taken away again, so sudo never breaks.
RIGHTS = r"""set -eu
sudo -v || { echo 'nothing changed: that was not the password of this machine'; exit 1; }
if ! sudo visudo -cq; then echo 'nothing changed: another file of sudo is broken there, tell your agents'; exit 1; fi
me=$(id -un); file=/etc/sudoers.d/90-agent-all; new=/etc/sudoers.d/.90-agent-all.new
sudo sh -c "umask 227; printf '%s ALL=(ALL) NOPASSWD: ALL\n' '$me' > $new"
if ! sudo visudo -cf $new; then sudo rm -f $new; echo 'not changed: the rule was not valid'; exit 1; fi
sudo mv $new $file
if ! sudo visudo -cq; then sudo rm -f $file; echo 'taken back: sudo did not accept it'; exit 1; fi
sudo -k; sudo -n true"""
TRY = r"""for a in %s; do ( t=$(LC_ALL=C timeout 5 bash -c "</dev/tcp/$a/${PORT:-22}" 2>&1); case "$?:$t" in 0:*|*refused*) echo OPEN $a;; 124:*) echo SHUT $a;; *) echo UNCLEAR $a;; esac ) & done; wait"""


def ssh(machine, command, tty=False):
    argv = machine_allocator.ssh_argv(machine)
    if tty:
        return subprocess.run([a.replace("BatchMode=yes", "BatchMode=no") for a in argv[:-1]] + ["-t", argv[-1], command])
    return subprocess.run([*argv, command], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)


def workers():
    return [m for m in machine_allocator.read_registry()["machines"] if not m.get("local") and m.get("ssh") and m.get("state") == "ready"]


def rights_missing(machine):
    done = ssh(machine, "sudo -n true")
    if done.returncode == 255:
        return "the machine does not answer"
    return "" if not done.returncode else "sudo asks for a password there"


def until(test):
    """Waits for what the person does on a page, and sees by itself when it is done. Enter goes on without it."""
    print("This goes on by itself as soon as it is done. Enter skips it.", flush=True)
    while missing(test):
        if select.select([sys.stdin], [], [], 5)[0]:
            sys.stdin.readline()
            return


def give_rights(machine):
    print(f"After this every agent on {machine['name']} can change that whole machine without you, and use the keys that lie there.\n"
          "To undo it: delete /etc/sudoers.d/90-agent-all there. Now type that machine's own password when it asks.")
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


def stop_the_end(machine):
    print(f"On the page: find {machine['name']}, the menu with the three dots at the end of its row, Disable key expiry.")
    print(MACHINES_PAGE)
    webbrowser.open(MACHINES_PAGE)
    until(lambda: key_ends(machine))


def devices():
    """{address: name} of every device of the tailnet that is on now, this computer first."""
    status = login_ends.answer([login_ends.tailscale(), "status", "--json"])
    return {p["TailscaleIPs"][0]: "this computer" if p is status["Self"] else p.get("DNSName", "").split(".")[0] or p["HostName"]
            for p in [status["Self"], *(status.get("Peer") or {}).values()] if p.get("Online") or p is status["Self"]}


def reaches_others(machine):
    """Why this machine may still start a connection to another of the human's devices, or ''. A refused connection reached the device;
    one that the rules stop gets no answer at all."""
    done = ssh(machine, "tailscale status --json")
    if done.returncode:
        raise ValueError("tailscale does not answer")
    own = json.loads(done.stdout)["Self"]
    if TAG not in (own.get("Tags") or []):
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


SHOWN_RULES = []


def limit(machine):
    if not SHOWN_RULES:
        SHOWN_RULES.append(True)
        print("First the rules, once for all machines. Copy the old text into a note first: putting it back undoes this step. If the page holds only Tailscale's own text, replace all of it with this and save. "
              "If it holds this already, change nothing. If you added rules of your own, press Enter here and tell your agents: put the rules of set-up-once together with mine.\n"
              f"{RULES}\nWith them your own devices still reach everything. The agent machines no longer reach each other or your devices, "
              f"and Tailscale's own SSH and public web addresses (Funnel) end on them; agents use neither.\n{RULES_PAGE}\nThen, on the second page:")
        webbrowser.open(RULES_PAGE)
    print(f"Find {machine['name']}, the three dots, Edit tags, choose {TAG}, save. A tag comes off only when that machine signs in again.\n{MACHINES_PAGE}")
    webbrowser.open(MACHINES_PAGE)
    until(lambda: reaches_others(machine))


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


def narrow_key(profile):
    project = f"{database.account.NAME}-{profile}"
    print(f"On the page: make a new token for the project {project} alone. Read and write: Project settings, Database, Database config. "
          "Read only: Connection pooling. Choose the longest life it offers. Then paste it below; nothing shows while you paste.")
    webbrowser.open(database.TOKENS)
    print(database.TOKENS)
    subprocess.run([sys.executable, str(BIN / "config_db_setup.py"), "key", profile])
    if wide_key(profile):
        return  # the new key was not taken, so the old one and its date stay
    while True:
        end = input("The day the page shows as its end, like 2027-12-26, or Enter if it has none: ").strip()
        try:
            end = end and datetime.date.fromisoformat(end).isoformat()
            break
        except ValueError:
            print("That is no day in the form 2027-12-26.")
    login_ends.key_file(profile).parent.mkdir(parents=True, exist_ok=True)
    login_ends.key_file(profile).write_text(end)
    held = {m["name"]: ssh(m, f"test -s ~/.config/agents/config-db/{profile}.key").returncode for m in workers()}
    for name in [name for name, code in held.items() if code == 255]:
        print(f"{name} does not answer: whether an old key lies there is not known.")
    also = [name for name, code in held.items() if code == 0]
    if also:
        print(f"The same key also lies on {', '.join(also)}. There: python3 ~/.agents/bin/config_db_setup.py key {profile}")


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
            why = why or queue.landing_lines_missing(folder) or queue.unchecked(folder)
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


def github():
    done = subprocess.run(["gh", "api", "user", "--silent"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    return "" if not done.returncode else "agents can't use GitHub here"


def nothing():
    print("No step for you: your agents repair this.")


def steps():
    """[(name, what is missing or '', do it)]. The last ones are what agents asked a person for in the weeks before: each is tried without one."""
    out = []
    for m in workers():
        out.append((f"{m['name']}: agents may install what they need", lambda m=m: rights_missing(m), lambda m=m: give_rights(m)))
        out.append((f"{m['name']}: it can't reach your other devices by itself", lambda m=m: reaches_others(m), lambda m=m: limit(m)))
        out.append((f"{m['name']}: its key to the other machines never ends", lambda m=m: key_ends(m), lambda m=m: stop_the_end(m)))
    for profile in boundaries.profiles():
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
        for n, (name, test, do) in enumerate(left, 1):
            print(f"\n{n} of {len(left)}. {name}")
            try:
                do()
            except Exception as failed:  # noqa: BLE001 - one step that breaks never ends the sitting
                print(f"This step broke ({type(failed).__name__}: {str(failed)[:200]}); your agents repair it.")
            why = missing(test)
            print(f"Not done yet: {why}. Go on, and run this again later." if why else "Done.")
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
