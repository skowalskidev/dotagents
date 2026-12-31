#!/usr/bin/env python3
"""A new machine for agents: one list for its owner, one run for us, one sitting for the human, and a check that names what is still missing.

  machine_onboard.py owner --os macos|linux [--xcode] [--key FILE.pub] [--user agents] [--own]   the whole list for whoever runs the machine
  machine_onboard.py check <machine | user@host> [--xcode]    done, the owner's part, the agents' part; reads only
  machine_onboard.py setup <machine> --profile <name> [--repo FOLDER] [--off-limits TEXT]    all of the agents' part in one run: this config, what the machine
                    knows of us, Herdr, programs, skill packs, the project with its packages. Before the sitting and once after it; what is done stays
  machine_onboard.py signin <machine> --profile <name> [--repo Org/repo] [--test-payments '~/<checkout>/.env']    the passphrase of our key for it when the
                    keychain here does not hold it yet, GitHub, Claude, Codex, the machine's login for the
                    shared work database after a typed yes, Claude's first start, and test keys of its own if the human wants them: each page opens by itself in the
                    browser profile of that side, the human only clicks and pastes there

`owner` before anyone can reach the machine, `check` after it, so nobody is asked for what is done. An agent sends `owner` only with the human's
word. `signin` needs a terminal: an agent opens the tab, the human acts in it. Guide: references/remote-machine-setup.md § Run order
"""
# mainstream: a LaunchAgent, as GitLab Runner documents it for macOS, https://docs.gitlab.com/runner/install/osx/; tailscaled before a login, https://tailscale.com/kb/1065/macos-variants
import argparse
import base64
import getpass
import json
import os
from pathlib import Path
import pty
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

sys.path.insert(0, str(Path(__file__).resolve().parent))
import boundaries  # noqa: E402
import config_db_setup as database  # noqa: E402
import config_home  # noqa: E402
import machine_allocator  # noqa: E402
import nightly_landing  # noqa: E402

STORE = "https://itunes.apple.com/lookup?id=497799835&country=us"  # Xcode in the App Store: its version and the macOS it needs
PAGES = re.compile(r"https://(?:claude\.ai|claude\.com|platform\.claude\.com|auth\.openai\.com|github\.com/login/device)[^\s\x1b]*(?=[\s\x1b])")
CODE = re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{4,5}\b")
ROOM = 60  # GB free that Xcode, one iOS runtime and a project need; our own figure
# With both installed, one round of work: a work folder with packages and web build 2, an iPhone build 4, a used simulator 4, Docker's disk with one
# stack 7 (measured on the shared Mac, 31 Dec 2026), and the 10 local-capacity.py keeps for swap (DISK_FLOOR_GIB). An iOS runtime alone is 8.3.
WORK_ROOM, RUNTIME = 30, 10

READ = {"macos": r"""
p system "macOS $(sw_vers -productVersion)"; p xcode "$(defaults read /Applications/Xcode.app/Contents/Info CFBundleShortVersionString 2>/dev/null)"
[ -d /Applications/Xcode.app ] && xcrun simctl runtime list 2>/dev/null | grep -q '^iOS .*(Ready)' && p phone yes  # without Xcode xcrun opens a window
p free "$(df -g "$HOME" | awk 'NR==2{print $4}')"
p sleep "$(pmset -g | awk '$1=="sleep"{print $2}')"; p power "$(pmset -g | awk '$1=="autorestart"{print $2}')"
fdesetup status 2>/dev/null | grep -q 'is On' && p locked yes || p locked no
p auto "$(defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser 2>/dev/null)"
pgrep -x tailscaled >/dev/null && p early yes
launchctl print "gui/$(id -u)/dev.dotagents.herdr-core" >/dev/null 2>&1 && p entry yes || { [ -f "$HOME/Library/LaunchAgents/dev.dotagents.herdr-core.plist" ] && p entry waits; }
p beside "$(ls /Library/LaunchDaemons 2>/dev/null | grep -v '^com\.apple\.\|^com\.tailscale\.' | sed 's/\.plist$//' | tr '\n' ' ')"
""", "linux": r"""
p system "$(. /etc/os-release; echo "$PRETTY_NAME")"; p free "$(df -BG --output=avail "$HOME" | tail -1 | tr -dc 0-9)"
{ systemd-detect-virt -q --vm || [ "$(systemctl is-enabled suspend.target 2>/dev/null)" = masked ]; } 2>/dev/null && p sleep 0
lsblk -no TYPE 2>/dev/null | grep -q crypt && p locked yes
[ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" = yes ] && p auto "$(id -un)"
[ "$(systemctl is-enabled tailscaled 2>/dev/null)" = enabled ] && p early yes
[ "$(systemctl --user is-enabled agents-herdr-start.service 2>/dev/null)" = enabled ] && p entry yes
"""}
PATHS = 'export PATH="$HOME/.local/launchers:/usr/local/bin:$HOME/.local/bin:$PATH"; '  # a sign-in of no login shell finds the programs too
BOTH = PATHS + r"""p() { printf '%s=%s\n' "$1" "$2"; }; p me "$(id -un)"
claude auth status 2>/dev/null | grep -q '"authMethod": *"claude.ai"' && p claude yes
grep -q '"hasCompletedOnboarding": *true' "$HOME/.claude.json" 2>/dev/null && p first yes
sudo -n true 2>/dev/null && p rights yes; grep -q '"offLimits": *"[^"]' "$HOME/.agents/identity.local.json" 2>/dev/null && p limits yes
# npm's own folder is the only one the nightly pass (bin/machine_needs.py) and Claude Code's updater write to; npm itself comes with Node.
root=$(npm root -g 2>/dev/null); root=$(readlink -f "$root" 2>/dev/null); [ -n "$root" ] && p npm yes; [ ! -d "$root/@openai/codex" ] && old=" codex" || old=""
for f in "$HOME"/.local/bin/*; do r=$(readlink -f "$f" 2>/dev/null); case "$r" in "$root"/*|*/node_modules/npm/*) ;; */node_modules/*) old="$old ${f##*/}" ;; esac; done
p old "$(printf '%s\n' $old | sort -u | tr '\n' ' ')"
sed -n 's/^\[\([a-z0-9_-]*\)\]$/database_\1=yes/p' "$HOME/.config/agents/config-db/pg_service.conf" 2>/dev/null
codex login status 2>&1 | grep -q ChatGPT && p codex yes; gh auth status -h github.com >/dev/null 2>&1 && p github yes
if [ "$(uname -s)" = Darwin ]; then p os macos; @macos@ else p os linux; @linux@ fi
""".replace("@macos@", READ["macos"]).replace("@linux@", READ["linux"])

# The one rule for `sudo` without a password, run as root for the user $u, only by a person's own hand: here and in dotfiles/set-up-once.py. It counts only
# once visudo has read it; a wrong one is taken away again, so sudo never breaks. A second user of ours gets a file of its own (sudo skips a name with a dot). 31 Dec 2026: without it a shared Mac had no containers, and its owner was asked twice.
RIGHTS = r"""visudo -cq || { echo "Nothing changed: another file of sudo is broken there."; exit 1; }
f=/etc/sudoers.d/90-agent-all; n=/etc/sudoers.d/.90-agent-all.new
[ ! -s $f ] || grep -q "^$u " $f || f=$f-$(echo $u | tr . _)
(umask 227; echo "$u ALL=(ALL) NOPASSWD: ALL" > $n)
visudo -cf $n >/dev/null || { rm -f $n; echo "Not changed: the rule was not valid."; exit 1; }
mv $n $f; visudo -cq || { rm -f $f; echo "Taken back: sudo did not accept it."; exit 1; }
"""

# What the owner pastes once. It asks for their password, lets this one user in and says what it did. A second AllowUsers line adds to the first.
BLOCK = {"macos": r"""sudo bash -c '
u=%(user)s; k="%(key)s"
id $u >/dev/null 2>&1 || { echo "Make the user $u first (the step above)."; exit 1; }
h=/Users/$u; mkdir -p $h/.ssh; touch $h/.ssh/authorized_keys
grep -qF "$k" $h/.ssh/authorized_keys || echo "$k" >> $h/.ssh/authorized_keys
chown -R $u:staff $h/.ssh; chmod 700 $h/.ssh; chmod 600 $h/.ssh/authorized_keys
a=$(/usr/sbin/sshd -T 2>/dev/null | sed -n "s/^allowusers //p")
if [ -n "$a" ] && ! echo $a | grep -qw $u; then echo "AllowUsers $u" > /etc/ssh/sshd_config.d/050-$u.conf; fi
pmset -a sleep 0 autorestart 1
""" + RIGHTS + r"""dseditgroup -o edit -a $u -t user admin
echo "Done: $u may sign in with our key and is an administrator without a password (to take that back: sudo rm $f). This Mac stays awake and starts after a power cut."'""", "linux": r"""sudo bash -c '
u=%(user)s; k="%(key)s"
id $u >/dev/null 2>&1 || useradd -m -s /bin/bash $u
h=$(getent passwd $u | cut -d: -f6); mkdir -p $h/.ssh; touch $h/.ssh/authorized_keys
grep -qF "$k" $h/.ssh/authorized_keys || echo "$k" >> $h/.ssh/authorized_keys
chown -R $u: $h/.ssh; chmod 700 $h/.ssh; chmod 600 $h/.ssh/authorized_keys
a=$(sshd -T 2>/dev/null | sed -n "s/^allowusers //p")
if [ -n "$a" ] && ! echo $a | grep -qw $u; then echo "AllowUsers $u" > /etc/ssh/sshd_config.d/050-$u.conf; systemctl reload ssh || systemctl reload sshd; fi
loginctl enable-linger $u
""" + RIGHTS + r"""echo "Done: $u may sign in with our key and is an administrator without a password (to take that back: sudo rm $f). Its programs start with the machine."'"""}
READ_FIRST = ("What it allows: {user} can then change this whole machine without asking, so nobody comes back to you for an installation. That it leaves other people's "
              "programs and homes alone is a rule our agents follow; nothing in the machine enforces it. To take it back: sudo rm /etc/sudoers.d/90-agent-all; the last line prints the name, a second user has one of its own")

TAIL = {"macos": ("Tailscale, so that I reach the Mac also when nobody is logged in. With Homebrew there, paste this and sign in on the page it names:\n"
                  "brew install --formula tailscale && sudo brew services start tailscale && sudo tailscale up\n"
                  "Without Homebrew: install the app (https://tailscale.com/download) and sign in."),
        "linux": "Install Tailscale (https://tailscale.com/download) and sign in. It starts with the machine."}
# Automatic login: https://support.apple.com/en-us/102316, it asks for that user's own password, so an administrator's right does not replace it. FileVault: Apple's
# `man apple_ssh_and_filevault`; on 31 Dec 2026 the shared Mac mini had it on minutes after its upgrade, off before.
LOCKED = ("FileVault (System Settings > Privacy & Security) is your choice. Off: also set System Settings > Users & Groups > \"Automatically log in as\": {user}. Then the Mac "
          "works again by itself after a restart; whoever stands at it is in the {user} user, not in yours, and the disk is not encrypted. On: the disk is encrypted, "
          "and after each restart someone types a password before I can reach it, at the Mac or with ssh from its own network (macOS 26 and later). "
          "Tell me which one, and with it on, who does that.")
SHARE = "In https://login.tailscale.com/admin/machines: this machine > Share, and send me the link."
JOIN = "In https://login.tailscale.com/admin/machines: this machine > Disable key expiry."
TELL = "Tell me what else runs there that we must leave alone, and when the machine may restart."


def store():
    """(Xcode's version, the macOS it needs, its download in GB) as the App Store says now, or None."""
    try:
        with urllib.request.urlopen(STORE, timeout=15) as answer:
            row = json.load(answer)["results"][0]
        return row["version"], row["minimumOsVersion"], int(row["fileSizeBytes"]) / 1e9
    except (OSError, ValueError, KeyError, IndexError):
        return None


def xcode_step():
    now = store()
    if not now:
        return "Update macOS to the newest version, then install Xcode from the App Store and open it once. Start with this, it takes longest."
    return (f"Update macOS to {now[1]} or later, then install Xcode {now[0]} from the App Store ({now[2]:.0f} GB) and open it once. "
            f"Keep {ROOM} GB free. Start with this, it takes longest.")


def owner(system, user="agents", key="", xcode=False, own=False):
    """The one message for the machine's owner: everything only they can do, in the order that saves them waiting."""
    net = JOIN if own else SHARE
    paste = f"Open Terminal, paste this and type your password once. {READ_FIRST.format(user=user)}\n" + BLOCK[system] % {"user": user, "key": key or "<our public key>"}
    if system == "macos":
        steps = [xcode_step()] if xcode else []
        steps += [f"System Settings > Users & Groups > Add User: a Standard user named {user}. The password is yours to choose.",
                  f"System Settings > General > Sharing > Remote Login: on. Under \"Allow access for\" add {user}.",
                  paste, TAIL[system], LOCKED.format(user=user), net, TELL]
    else:
        steps = [paste, TAIL[system], net, TELL]
    return "\n".join(f"{n}. {step}" for n, step in enumerate(steps, 1))


def number(text):
    return tuple(int(n) for n in re.findall(r"\d+", text or "")[:3])


def judge(facts, xcode=False, now=None):
    """[(who, what, detail)]: done, OWNER, AGENTS or NOTE. The owner's lines are the same texts as in their list."""
    mac, me, rows = facts.get("os") == "macos", facts.get("me", "agents"), []
    add = lambda who, what, detail="": rows.append((who, what, detail))
    add("done", "we can sign in", f"as {me}, {facts.get('system', 'system not read')}")
    add("done" if facts.get("rights") else "OWNER", "we install what we need ourselves", "" if facts.get("rights") else
        "sudo asks for a password: the paste block of `owner`, or on a machine of the human's own `dotfiles/set-up-once.py`. By a person's hand, never by an agent")
    if mac and xcode:
        have, need = number(facts.get("system")), number(now[1]) if now else ()
        fits = facts.get("xcode") and have >= need
        ask = xcode_step() if have < need or not now else f"Install Xcode {now[0]} from the App Store ({now[2]:.0f} GB) and open it once. The macOS there fits."
        add("done" if fits else "OWNER", "Xcode", f"Xcode {facts['xcode']}" if fits else ask)
    free = int(facts.get("free") or 0)
    stands, need = facts.get("xcode"), 0 if not xcode else ROOM if not facts.get("xcode") else WORK_ROOM + (0 if facts.get("phone") else RUNTIME)
    add("done" if free >= need else "AGENTS" if stands else "OWNER", "free disk", f"{free} GB" + (
        "" if free >= need else f", Xcode and its simulator need {need}" if not stands else
        f", a round of work{'' if facts.get('phone') else ' and the iPhone simulator'} needs {need}: remove finished work folders there first (/sk:meta-cleanup-worktrees)"))
    if facts.get("sleep") == "0":
        add("done", "stays awake")
    else:
        add("OWNER", "stays awake", "paste: sudo pmset -a sleep 0" if mac else "the one line with your password (dotfiles/remote-box-sudo.sh)")
    if mac and facts.get("power") in ("0", "1"):  # a laptop has no such setting
        add("done" if facts["power"] == "1" else "OWNER", "starts after a power cut", "" if facts["power"] == "1" else "paste: sudo pmset -a autorestart 1")
    if facts.get("locked") == "yes":
        add("NOTE", "comes back after a restart", "FileVault is on: a person types a password after each restart, at the Mac or with ssh from its own network. "
            "The owner's choice: never switch it off for us" if mac else "the disk is encrypted: a person unlocks it at each start. Leave it on")
    elif facts.get("auto") == me or mac and facts.get("early"):
        add("done", "comes back after a restart", ("FileVault is off, " if mac else "") + (
            "and it logs in by itself" if mac and facts.get("auto") == me else "nobody has to log in: Tailscale starts with the Mac, and our connection starts Herdr" if mac else "Linux starts our programs"))
    else:
        add("OWNER", "comes back after a restart", LOCKED.format(user=me) if mac else f"paste: sudo loginctl enable-linger {me}")
    add("done" if facts.get("entry") else "AGENTS", "Herdr starts by itself", {"yes": "", "waits": f"at the next login of {me}, who is not logged in now"}.get(
        facts.get("entry"), "bash ~/.agents/dotfiles/herdr-startup.sh there"))
    script, old = f"bash ~/.agents/dotfiles/{'mac-worker' if mac else 'remote-box'}-userspace.sh there", facts.get("old", "").split()
    add("done" if facts.get("npm") and not old else "AGENTS", "programs stay up to date", "" if facts.get("npm") and not old else
        f"{', '.join(old)}: not in the folder that updates reach. {script}, then remove an old copy once no program runs from it" if facts.get("npm") else f"no npm there yet: {script}")
    out = [name for name in ("github", "claude", "codex") if not facts.get(name)]
    add("AGENTS" if out else "done", "signed in", f"{', '.join(out)}: prepare the tab with `machine_onboard.py signin`, then the human signs in" if out else "GitHub, Claude, Codex")
    if facts.get("claude"):
        add("done" if facts.get("first") else "AGENTS", "Claude's first start", "" if facts.get("first") else
            "a new user's first chat stops at the text style and security pages, so no job starts yet: `machine_onboard.py signin`, then the human presses Enter")
    if facts.get("key"):  # the only fact of this machine here: what stands between it and the new one after a restart
        add(*{"opens": ("done", OUR_KEY), "shut": ("AGENTS", OUR_KEY, "the keychain was read and holds no passphrase for it: `machine_onboard.py signin`, then the human "
             "types it once into ssh-add's own question. Never typed by an agent"),
             "unseen": ("NOTE", OUR_KEY, "not checked yet: the keychain can't be read now, as behind a locked screen. Nothing is missing by that. The two-hour look reads "
                        "it once the screen is open, and so does this check")}[facts["key"]])
    for profile in facts.get("shares", "").split():
        has = facts.get(f"database_{profile}")
        add("done" if has else "AGENTS", f"the shared work database of {profile}", "" if has else
            "no login of its own yet, so its messages and tasks wait: `machine_onboard.py signin`, then the human types yes. Never typed by an agent")
    if facts.get("beside", "").strip():
        add("NOTE" if facts.get("limits") else "AGENTS", "runs beside us, leave it alone", facts["beside"].strip() + (
            "" if facts.get("limits") else ": say so in `offLimits` of its identity.local.json, which every chat and worker there gets at its start"))
    return rows


OUR_KEY = "this Mac opens its key by itself after a restart"


def our_key(row):
    """(what stands for the key of this machine's line after a restart of the Mac here, the key): bin/tab_resume.py tries it in an agent that holds
    nothing. ("", None) elsewhere, and where neither its row nor ~/.ssh/config names a key."""
    import tab_resume
    files = machine_allocator.ssh_keys(row) if row and tab_resume.his_mac() else []
    return (tab_resume.verdict(files, ahead=True), files[0]) if files else ("", None)


def save_key(row):
    """The person types the passphrase into ssh-add itself, and macOS keeps it in their keychain. No program of ours reads or stores it."""
    import tab_resume
    print("Type the passphrase of this key once. The question comes from macOS' own ssh-add, and your keychain keeps the answer.")
    subprocess.run([*tab_resume.ADD, str(our_key(row)[1])])
    return "" if our_key(row)[0] == tab_resume.OPENS else "the keychain does not give it out yet"


def row_of(machine):
    return next((m for m in machine_allocator.read_registry().get("machines", []) if machine in (m.get("name"), m.get("ssh"))), {})


def facts_of(machine):
    done = subprocess.run([*machine_allocator.ssh_argv(machine, timeout=10), "bash -s"], input=BOTH, capture_output=True, text=True, timeout=90)
    facts = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    if "os" not in facts:
        raise ConnectionError(done.stderr.strip().splitlines()[-1] if done.stderr.strip() else f"exit {done.returncode}")
    row = row_of(machine)
    return {**facts, "shares": " ".join(databases(row)), "key": (state := our_key(row)[0]), "key_opens": "yes" if state == "opens" else ""}


def databases(row):
    """The profiles whose shared database the agents of a registered machine use: those of the work it takes, as far as one is set up here."""
    known, kinds = boundaries.profiles(), {s["boundary"] for s in row.get("subscriptions") or []}
    return [p for p in known if p in database.services() and known[p]["class"] in kinds]


# The agents' part on the machine: each part says how long it took or why it failed, and the next one still runs. The project comes when its remote answers there, so after
# the sitting; until then its version files alone say which Node and Deno it needs. "$@": its folder, its remote, .nvmrc, .dvmrc, git's name and address.
SETUP = r"""export PATH="$HOME/.local/launchers:$HOME/.local/bin:$PATH"  # our programs before the ones of somebody else there
repo=$1 origin=$2 nvm=$3 dvm=$4 name=$5 mail=$6; A="$HOME/.agents" L="$HOME/.local/state/agents/setup"; mkdir -p "$L"; bad=0
part() { local n=$1 s=$(date +%s) r; shift; "$@" > "$L/$n.log" 2>&1 < /dev/null; r=$?
  if [ $r = 0 ]; then echo "done    $n, $(( $(date +%s) - s )) s"; else bad=1; echo "FAILED  $n: $(tail -1 "$L/$n.log" | cut -c1-200) (whole: $L/$n.log)"; fi; }
names() { git -C "$A" config core.fileMode false && python3 "$A/bin/config_home.py" lockdown && { [ -z "$name" ] || git config --global user.name >/dev/null || git config --global user.name "$name"; } &&
  { [ -z "$mail" ] || git config --global user.email >/dev/null || git config --global user.email "$mail"; }; }
project() { [ -e "$HOME/$repo/.git" ] || { mkdir -p "$(dirname "$HOME/$repo")" && git clone -q "$origin" "$HOME/$repo"; }; }
programs() { bash "$A/dotfiles/remote-box-userspace.sh" "$pins"; }
packages() { (cd "$HOME/$repo" && git ls-files '*package-lock.json' package-lock.json | sort -u | while read -r f; do
  d=$(dirname "$f"); [ -d "$d/node_modules" ] || (cd "$d" && npm ci --no-audit --no-fund) || exit 1; done); }
links() { bash "$A/bin/agents-link.sh" install; bash "$A/bin/agents-link.sh" check && python3 "$A/bin/agent_runtime.py" install && { r=$(git -C "$A" status --porcelain); [ -z "$r" ] || { echo "changed files stop the updates:" $r; false; }; }; }
packs() { bash "$A/bin/install-third-party-skills.sh" --setup-gstack; }
part names names; pins="$L/pins"; mkdir -p "$pins"; printf %s "$nvm" > "$pins/.nvmrc"; printf %s "$dvm" > "$pins/.dvmrc"; there=""
if [ -n "$repo" ]; then
  if [ -e "$HOME/$repo/.git" ] || GIT_TERMINAL_PROMPT=0 git ls-remote -q "$origin" HEAD >/dev/null 2>&1; then part project project; [ -e "$HOME/$repo/.git" ] && there=yes pins="$HOME/$repo"
  else echo "waits   project: $origin does not open there before the sign-in. Run this again after it"; fi; fi
part programs programs; hash -r; [ -z "$there" ] || part packages packages; part links links; part packs packs; exit $bad"""
PUT = r"""umask 077; f="$HOME/$1"; mkdir -p "${f%/*}" && cat > "$f.new" && chmod 600 "$f.new" && mv "$f.new" "$f" """


def overlay(name, off_limits=""):
    """What a machine of one profile knows of us: that side's names alone. Another side's accounts, projects and login folders stay here."""
    ident, side = boundaries.identity(), boundaries.profiles()[name]
    keys = ("workOrgMatch", "workEmail", "workClaudeLogins", "workCloudProjects") if side["class"] == "work" else ("personalEmail", "personalCloudProject")
    out = {k: ident[k] for k in (*keys, "workerProviderOrder") if ident.get(k)}
    out["profiles"] = {name: {k: side[k] for k in ("label", "class", "match", "emails", "cloudProjects", "owner") if side.get(k)}}
    if not side["owner"]:
        mine = boundaries.profiles()[boundaries.owner()]
        out["profiles"][boundaries.owner()] = {"label": mine["label"], "class": mine["class"], "owner": True}
    roots = ident.get("connectorRoots") or {}
    root = roots.get(name) or roots.get(side["class"]) or ""
    out["connectorRoots"] = {side["class"]: root if root.startswith("~/") else f"~/.config/agents/connectors/{side['class']}"}
    out["configHomeHost"] = ident.get("configHomeHost") or config_home.short_host()
    return {**out, "offLimits": off_limits} if off_limits else out


def there(machine, script, *args, **how):
    return subprocess.run([*machine_allocator.ssh_argv(machine, timeout=10), shlex.join(["bash", "-c", script, "setup", *args])], text=True, **how)


NOTE = "Only the plans signed in on this machine, by machine_onboard.py setup; the whole list is on the home machine."


def plans(machine, side):
    """The plans signed in there, from the list here: without it, workers there know no limit. Reset times are read live, so none travels.
    Nothing when nobody is signed in or somebody wrote a list there by hand; our own is made anew, since a second login can come later."""
    look = PATHS + "cat ~/.config/agents/subscriptions.local.json 2>/dev/null || echo '{}'; echo; echo ====; claude auth status 2>/dev/null || echo '{}'; echo ====; codex login status 2>&1"
    try:
        had, said, codex = there(machine, look, capture_output=True, timeout=60).stdout.split("====")
        had, said = json.loads(had), json.loads(said)
        rows = json.loads((Path.home() / ".config/agents/subscriptions.local.json").read_text())["subscriptions"]
    except (OSError, ValueError, KeyError):
        return ""
    if had and had.get("note") != NOTE:
        return ""
    keep = [{k: v for k, v in r.items() if k not in ("stated", "weekly_reset", "resets_at")} for r in rows
            if r.get("account", "").lower() == str(said.get("email")).lower() or "ChatGPT" in codex and r.get("provider") == "openai" and r.get("account", "").lower() in ("", *side["emails"])]
    return json.dumps({"note": NOTE, "subscriptions": keep, "parked": []}, indent=1) if keep else ""


def setup(machine, profile, folder=None, off_limits=""):
    """The agents' part of references/remote-machine-setup.md § Run order. Returns 0 when each part is done; what waits for a person is named by `check`."""
    side = boundaries.profiles().get(profile)
    if side is None:
        raise SystemExit(f"no profile {profile}; there is: {', '.join(boundaries.profiles())}")
    git = lambda *a: subprocess.run(["git", "-C", str(folder or Path.home()), *a], capture_output=True, text=True).stdout.strip()
    repo = str(folder.relative_to(Path.home())) if folder else ""
    pin = lambda name: (folder / name).read_text().strip() if folder and (folder / name).is_file() else ""
    done = there(machine, "bash -s", input=(Path(__file__).resolve().parents[1] / "dotfiles/cloud-setup.sh").read_text(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if done.returncode:
        print(f"FAILED  config: {done.stdout.strip()[-300:]}")
        return 1
    print("done    config", flush=True)
    was = json.loads(there(machine, "cat ~/.agents/identity.local.json", capture_output=True).stdout or "{}")
    now = {**overlay(profile, off_limits), **({} if "_comment" in was else {k: v for k, v in was.items() if not (k == "offLimits" and off_limits)})}  # what somebody wrote there stays
    wrote = [there(machine, PUT, ".agents/identity.local.json", input=json.dumps(now, indent=2) + "\n")] if now != was else []
    kind, root = next(iter(now["connectorRoots"].items()))
    wrote += [there(machine, '[ -s "$HOME/$1" ] || { ' + PUT + "; }", root[2:] + "/index.json", input=json.dumps({"boundary": kind, "match": side["match"]}, indent=2) + "\n")]
    if signed := plans(machine, side):
        wrote += [there(machine, PUT, ".config/agents/subscriptions.local.json", input=signed)]
    missed = any(w.returncode for w in wrote)
    print(f"{'FAILED ' if missed else 'done   '} what it knows of us", flush=True)
    known = machine_allocator.herdr_machines()
    if known is None:
        missed = True
        print("FAILED  Herdr: it gives no list of machines here", flush=True)
    elif machine not in {m.get("name") for m in known}:
        ssh = machine_allocator.ssh_argv(machine)  # -C: Herdr sends its list of terminals whole at every change, and it packs to a tenth
        added = machine_allocator.run_hc(["hc", "machine", "add", "--via", shlex.join([ssh[0], "-C", *ssh[1:]]), "--name", machine, "--install"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        missed = missed or added.returncode != 0
        print("done    Herdr" if not added.returncode else f"FAILED  Herdr: {(added.stderr or added.stdout).strip()[-300:]}", flush=True)
    lease = 'python3 ~/.agents/bin/local-capacity.py run --owner machine-setup --wait-min 60 -- bash -c "$@"'
    code = there(machine, lease, SETUP, "setup", repo, git("remote", "get-url", "origin") if folder else "", pin(".nvmrc"), pin(".dvmrc"), git("config", "user.name"), git("config", "user.email"),
              stdin=subprocess.DEVNULL).returncode or int(missed)
    print(f"\nWhat is left (`machine_onboard.py check {machine}`):" if not code else f"\nNot whole yet (exit {code}). Run it again: what is done stays.", flush=True)
    for who, what, detail in judge(facts_of(machine)):
        if who in ("OWNER", "AGENTS") or what == OUR_KEY:
            print(f"{who:<7} {what}{': ' if detail else ''}{detail}")
    return code


def open_page(url, email=""):
    """In Chrome's profile of that address (--profile-email: without such a profile it has no effect), else in the default browser."""
    if sys.platform == "darwin" and email and Path("/Applications/Google Chrome.app").exists():
        if not subprocess.run(["open", "-na", "Google Chrome", "--args", f"--profile-email={email}", url]).returncode:
            return
    webbrowser.open(url)


def drive(argv, email):
    """Runs a sign-in of the other machine in this terminal, opens its page once and puts its one-time code into the clipboard."""
    seen = {"text": "", "page": False, "code": False}

    def read(fd):
        data = os.read(fd, 4096)
        if not data:
            raise OSError("the sign-in ended")  # after an empty read the pty.spawn of macOS' own Python 3.9 waits for the keyboard for ever
        seen["text"] = (seen["text"] + data.decode("utf-8", "replace"))[-8000:]
        page = PAGES.search(seen["text"])
        if page and not seen["page"]:
            seen["page"] = True
            open_page(page.group(0), email)
        code = CODE.search(re.sub(r"https://\S+|\x1b\[[0-9;]*m", " ", seen["text"]))
        if code and not seen["code"] and sys.platform == "darwin":
            seen["code"] = True
            subprocess.run(["pbcopy"], input=code.group(0), text=True)
            data += b"\r\n(The code is in your clipboard: paste it on the page.)\r\n"
        return data
    return pty.spawn(argv, read)


def ask(url, key, basic=False):
    """The status code and answer of one read at GitHub; the key travels in the header only."""
    word = "Basic " + base64.b64encode(f"x-access-token:{key}".encode()).decode() if basic else f"Bearer {key}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": word}), timeout=20) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as why:
        return why.code, b""


SAVE = r"""umask 077; IFS= read -r u && IFS= read -r k && [ -n "$k" ] || exit 9; f="$HOME/.config/gh/hosts.yml"; [ -e "$f" ] && exit 8; mkdir -p "${f%/*}"
printf 'github.com:\n    users:\n        %s:\n            oauth_token: %s\n    git_protocol: https\n    oauth_token: %s\n    user: %s\n' "$u" "$k" "$k" "$u" > "$f"
"""


def github_key(argv, machine, repo, email):
    """A key for one repository, made on a page that is filled in already. It is tried with reads, then saved there; nothing is shown or kept here."""
    org = repo.split("/")[0]
    page = "https://github.com/settings/personal-access-tokens/new?" + urllib.parse.urlencode({
        "name": f"agents {machine}"[:40], "description": f"Agents on {machine}: branches and pull requests of {repo}", "target_name": org,
        "expires_in": 366, "contents": "write", "pull_requests": "write"})
    print(f"The page is filled in. Your part there: Repository access > Only select repositories > {repo.split('/')[1]}, then Generate token, and copy it.\n"
          f"It belongs to {org} and opens that one repository, none of your own.")
    open_page(page, email)
    while True:
        key = getpass.getpass("Paste it here (it stays hidden). Enter alone skips: ").strip()
        if not key:
            return "skipped"
        if not re.fullmatch(r"github_pat_[A-Za-z0-9_]+", key):
            print("That is not such a key (it starts with github_pat_). Copy it again.")
            continue
        code, said = ask("https://api.github.com/user", key)
        if code == 200:
            break
        print(f"GitHub did not take it ({code}). Copy it again.")
    login = json.loads(said)["login"]
    push = ask(f"https://github.com/{repo}.git/info/refs?service=git-receive-pack", key, basic=True)[0]  # the answer to a push that sends nothing
    done = subprocess.run([*argv, SAVE], input=f"{login}\n{key}\n", capture_output=True, text=True, timeout=60)
    if done.returncode:
        return "it has a GitHub login already, nothing was changed" if done.returncode == 8 else f"the machine did not save it (exit {done.returncode})"
    return "" if push == 200 else f"saved, but it can't push to {repo} yet ({push}): the organisation may have to approve it"


def first_start(terminal):
    """A new user's first chat shows pages that no agent answers (31 Dec 2026: the first job on the shared Mac mini stood at them).
    It writes the picked style into the config's settings.json, and a changed file there stops every config update: a clean one is put back."""
    print("Claude opens here. Press Enter on the text style and on the pages after it, then type /exit.")
    subprocess.run([*terminal, PATHS + "cd ~/.agents && was=$(git status --porcelain settings.json); claude; [ -n \"$was\" ] || git checkout -q -- settings.json"])


PAY = ("STRIPE_TEST_PUBLISHABLE_KEY", "pk_test_", "STRIPE_TEST_SECRET_KEY", "sk_test_")
LEFT_OUT = "left out"


def pays(argv, file):
    """Whether the file there holds both test keys; only their number travels."""
    look = f"grep -cE '^(export )?({PAY[0]}={PAY[1]}|{PAY[2]}={PAY[3]})' " + (f'"$HOME"/{file[2:]}' if file.startswith("~/") else file)
    return subprocess.run([*argv, look], capture_output=True, text=True, timeout=60).stdout.strip() == "2"


def test_payments(argv, machine, file, email):
    """An own Stripe sandbox for this machine: its keys open neither live money nor another machine's test data. Steps: https://docs.stripe.com/sandboxes/dashboard/manage"""
    if pays(argv, file):
        return ""
    print(f"Optional: test payments on {machine}. Everything else works without them. Enter alone leaves them out.\n"
          "Your part on the page that opens, in the account that takes your payments:\n"
          f"  1. Account picker > Switch to sandbox > Create sandbox. Name: {machine}. Then Create sandbox.\n"
          "  2. In that sandbox open its API keys page. Copy the publishable key, paste it here, then the same with the secret key. A live key is refused here.\n"
          "A sandbox is a test account: no real money moves, and its keys open nothing of the live one.")
    open_page("https://dashboard.stripe.com/", email)
    subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "set_secret.py"), "--on", machine, file, *PAY])
    if not pays(argv, file):
        return LEFT_OUT
    print("Nothing else to do: the project's first local start fills the empty sandbox with its test prices.")
    return ""


def no_database(machine, profile):
    done = there(machine, f"python3 ~/.agents/bin/config_db_setup.py check {profile}", capture_output=True, timeout=60, input="")
    if done.returncode == 255:
        return "the machine does not answer"
    return "" if f"PASS  {profile}: each login connects" in done.stdout else "its agents can't reach the shared work database"


def database_login(name, profile):
    """The human's yes to one login for one machine, here and in dotfiles/set-up-once.py. The worker's alone: enough for its messages and tasks. The whole
    set of a machine of the human's own: config_db_setup.py own-logins. Returns '' when it was made, else why not."""
    if not nightly_landing.person_here():
        return "only the human says yes to this, in a terminal that no agent started"
    short = re.sub("[^a-z0-9]", "", name.lower())[:16]
    print(f"This gives {name} one login of its own, worker_{short}, for the shared work database of {profile}: only what a worker needs.\n"
          "It does not put there: the login for your own typed words, the one that deletes old rows, the owner's password, the account's key.")
    if input("Your part: type yes. Enter alone leaves it for later: ").strip().lower() != "yes":
        return "skipped"
    database.own_logins(profile, short, name, ["worker"])
    return ""


def database_step(machine, profile):
    """database_login as one step of the sitting: what goes wrong there never ends the sitting."""
    try:
        return database_login(machine, profile)
    except (database.Stop, OSError, ValueError, subprocess.SubprocessError) as why:
        return f"{str(why)[:300]}. Your agents look at it"


def signin(machine, profile, repo=None, payments=None):
    side = boundaries.profiles().get(profile)
    if side is None:
        raise SystemExit(f"no profile {profile}; there is: {', '.join(boundaries.profiles())}")
    mail = boundaries.identity().get("workEmail" if side["class"] == "work" else "personalEmail") or ""
    email = mail if mail.lower() in side["emails"] else next(iter(side["emails"]), "")
    argv = machine_allocator.ssh_argv(machine, timeout=10)
    terminal = [a.replace("BatchMode=yes", "BatchMode=no") for a in argv[:-1]] + ["-tt", argv[-1]]
    row = row_of(machine)
    key = our_key(row)[0]
    steps = (*([("The key of this Mac for it", "key_opens", lambda: save_key(row))] if key in ("opens", "shut") else []),  # never asked because nobody could look
             ("GitHub", "github", (lambda: github_key(argv, machine, repo, email)) if repo
              else lambda: drive([*terminal, PATHS + "stty cols 900; gh auth login -h github.com -p https -w"], email)),
             ("Claude", "claude", lambda: drive([*terminal, PATHS + "stty cols 900; claude auth login"], email)),
             ("Codex", "codex", lambda: drive([*terminal, PATHS + "stty cols 900; codex login --device-auth"], email)),
             *([("Its login for the shared work database", f"database_{profile}", lambda: database_step(machine, profile))] if profile in database.services() else []),
             ("Claude's first start", "first", lambda: first_start(terminal)),
             *([("Test payments", None, lambda: test_payments(argv, machine, payments, email))] if payments else []))
    print(f"Signing {machine} in for {side['label']}. Each page opens by itself.")
    left = 0
    for n, (name, fact, do) in enumerate(steps, 1):
        print(f"\n{n} of {len(steps)}. {name}")
        if fact is None:
            print("Left out. Run this again if you want them." if do() == LEFT_OUT else "Done.")
            continue
        if facts_of(machine).get(fact):
            broken = no_database(machine, profile) if fact.startswith("database_") else ""  # a second login is never made here: it would end the first one
            left += bool(broken)
            print(f"It has one, but {broken}. No step for you: your agents repair this." if broken else "Already done.")
            continue
        why = do()
        why = why if isinstance(why, str) else ""
        there = facts_of(machine).get(fact)
        if there and fact == "github":  # git itself asks gh for the key
            subprocess.run([*argv, PATHS + "gh auth setup-git"], capture_output=True, timeout=60)
        left += bool(why) or not there
        print(f"Not done: {why or 'the machine does not show it yet'}. Run this again, it goes on here." if why or not there else "Done.")
    print("\nEverything is signed in. You can close this tab." if not left else f"\n{left} left.")
    return int(bool(left))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="do", required=True)
    one = sub.add_parser("owner")
    one.add_argument("--os", choices=sorted(BLOCK), required=True)
    one.add_argument("--user", default="agents", type=lambda v: v if re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", v) else parser.error("a plain user name"))
    one.add_argument("--key", type=Path)
    one.add_argument("--own", action="store_true", help="the human's own machine: it joins their network and is not shared")
    two = sub.add_parser("check")
    three = sub.add_parser("signin")
    four = sub.add_parser("setup")
    for part in (two, three, four):
        part.add_argument("machine")
    four.add_argument("--profile", required=True)
    four.add_argument("--repo", type=lambda v: Path(v).expanduser().resolve(), metavar="FOLDER", help="the project's folder on this machine: it stands at the same place under the home folder there")
    four.add_argument("--off-limits", default="", metavar="TEXT", help="one sentence: what others run there that no agent touches")
    for part in (one, two):
        part.add_argument("--xcode", action="store_true")
    three.add_argument("--profile", required=True)
    three.add_argument("--test-payments", metavar="FILE", type=lambda v: v if re.fullmatch(r"(~|/)[\w./-]+", v) else parser.error("a file there, absolute or from ~/"),
                       help="the project's env file on that machine, which Git ignores")
    three.add_argument("--repo", type=lambda v: v if re.fullmatch(r"[\w.-]+/[\w.-]+", v) else parser.error("Org/repo"))
    args = parser.parse_args(argv)
    if args.do == "owner":
        key = args.key.read_text().strip() if args.key else ""
        if key and not re.fullmatch(r"(ssh|ecdsa|sk)-[\w@.-]+ [A-Za-z0-9+/=]+( [\w@.-]*)?", key):
            parser.error("--key takes the public key, a file that ends in .pub")
        print(owner(args.os, args.user, key, args.xcode, args.own))
        return 0
    if args.do == "setup":
        return setup(args.machine, args.profile, args.repo, args.off_limits)
    if args.do == "signin":
        if not sys.stdin.isatty():
            parser.error("a person signs in here, in a terminal")
        home = str(Path.home()) + "/"  # his shell already wrote ~/ out as this machine's home
        file = args.test_payments
        return signin(args.machine, args.profile, args.repo, "~/" + file[len(home):] if file and file.startswith(home) else file)
    try:
        rows = judge(facts_of(args.machine), args.xcode, store() if args.xcode else None)
    except (OSError, ValueError, subprocess.SubprocessError) as why:
        print(f"OWNER   not reached: {why}\n        If the network answers and SSH says no, the paste block of `owner` was not run or an AllowUsers line shuts us out")
        return 1
    for who, what, detail in rows:
        print(f"{who:<7} {what}{': ' if detail else ''}{detail}")
    return int(any(who in ("OWNER", "AGENTS") for who, _, _ in rows))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nStopped. What is done stays done; run it again and it goes on.")
