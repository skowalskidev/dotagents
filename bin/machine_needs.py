#!/usr/bin/env python3
"""What each registered machine must have, so that any task can run on any of them, and the pass that makes it so.

  machine_needs.py check [machine ...]   name what each one lacks; changes nothing
  machine_needs.py fill [machine ...]    install what needs no password, name the rest (the nightly job does this on the home machine)

NEEDS is the one list, by kind of work; versions and packages come from the file that already owns them. A step that only a Mac can do stands
in MAC_ONLY and is never called missing. A Mac for agents gets the same pass without apt packages and systemd. A machine that Simon ruled out or put to sleep is not contacted.
"""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

HOME = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HOME / "bin"))

NEEDS = (  # (kind of work, what, which)
    ("every chat", "programs", "git gh jq rg python3 node npm npx uv claude codex hc gitleaks"),
    ("config checks", "programs", "ruby zsh bwrap ffmpeg psql docker"),
    ("web work", "programs", "deno pnpm stripe"),  # stripe: test payments on a local stack; never `stripe login`, whose session can reach live mode
    ("config checks", "packages", "dotfiles/apt-packages.txt"),
    ("config checks, local databases", "image", "IMAGE in bin/config_schema.py"),
    ("browser checks", "browsers", "chromium webkit"),
    ("every chat", "version", "Codex: the release that the home machine runs and has tested"),
    ("upkeep", "timer", "agents-session-reaper.timer"),
    ("after a restart", "start", "agents-herdr-start.service, and user services that run without a sign-in (linger)"),
)
MAC_ONLY = ("iPhone simulator and Xcode", "launchd jobs", "Homebrew and dotfiles/Brewfile", "fonts of macOS")
GAPS = "agent-config-host-gaps.json"  # bin/config-land-check.py: criteria a server left to the Mac

# Runs on the machine, as the ordinary user. One line per need: name|ok, installed, waits, lacks or failed|detail.
SCRIPT = r"""
fill=$1 codex=$2 image=$3 browsers=$4 timer=$5; shift 5
say() { printf '%s|%s|%s\n' "$1" "$2" "$3"; }
own=$HOME/.local/share/fnm/aliases/default/bin; lacks=""; linked=""; mac=""; [ "$(uname -s)" = Darwin ] && mac=1
[ -z "$mac" ] || PATH="$HOME/.local/launchers:$HOME/.local/bin:$PATH:/opt/homebrew/bin"  # as dotfiles/mac-worker-userspace.sh sets it for zsh
for t in "$@"; do
  [ "$mac$t" != 1bwrap ] || continue  # Codex uses macOS's own sandbox
  command -v "$t" >/dev/null 2>&1 && continue
  case "$fill$t" in 1pnpm) npm_name=pnpm ;; 1stripe) npm_name=@stripe/cli ;; *) npm_name= ;; esac
  [ -z "$npm_name" ] || [ -x "$own/$t" ] || PATH="$HOME/.local/bin:$own:$PATH" npm install -g --no-fund --no-audit "$npm_name@latest" >/dev/null 2>&1
  for d in "$own" "$HOME/.deno/bin"; do  # there, and on the path of an interactive shell only
    [ -x "$d/$t" ] && [ "$fill" = 1 ] && mkdir -p "$HOME/.local/bin" && ln -s "$d/$t" "$HOME/.local/bin/$t" 2>/dev/null && break
  done
  PATH="$HOME/.local/bin:$PATH" command -v "$t" >/dev/null 2>&1 && linked="$linked $t" || lacks="$lacks $t"
done
export PATH="$PATH:$HOME/.local/bin:$own"
[ -z "$linked" ] || say programs installed "linked into ~/.local/bin:$linked"
[ -z "$lacks" ] || say programs lacks "${lacks# }: bash ~/.agents/dotfiles/remote-box-userspace.sh"
[ -n "$linked$lacks" ] || say programs ok ""

if [ -z "$mac" ]; then
apt_lacks() { for p in $(sed 's/#.*//' "$HOME/.agents/dotfiles/apt-packages.txt"); do dpkg -s "$p" >/dev/null 2>&1 || printf '%s ' "$p"; done; }
add() { sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -q "$@" >/dev/null 2>&1; }
need=$(apt_lacks)
if [ -z "$need" ]; then say packages ok ""
elif [ "$fill" = 1 ] && sudo -n true 2>/dev/null; then
  add $need || { sudo -n apt-get update -q >/dev/null 2>&1; add $need; }
  left=$(apt_lacks); [ -z "$left" ] && say packages installed "$need" || say packages failed "$left"
else say packages lacks "$(echo $need | wc -w | tr -d ' ') packages, needs a password: sudo apt-get install -y $need"; fi

if ! docker version >/dev/null 2>&1; then say image lacks "Docker does not answer"
elif docker image inspect "$image" >/dev/null 2>&1; then say image ok ""
elif [ "$fill" != 1 ]; then say image lacks "docker pull $image"
elif docker pull -q "$image" >/dev/null 2>&1; then say image installed "$image"
else say image failed "docker pull $image"; fi
fi

cli=$(npm root -g 2>/dev/null)/playwright/cli.js
[ -f "$cli" ] || { [ "$fill" = 1 ] && npm install -g --no-fund --no-audit playwright@latest >/dev/null 2>&1; }
# Its own list of folders; one that is not there is a browser to fetch.
absent() { node "$cli" install --dry-run $browsers 2>/dev/null | sed -n 's/^ *Install location: *//p' | sort -u | while read -r d; do [ -d "$d" ] || basename "$d"; done | tr '\n' ' '; }
if [ ! -f "$cli" ]; then say browsers lacks "npm install -g playwright"
else
  need=$(absent)
  if [ -z "$need" ]; then say browsers ok ""
  elif [ "$fill" != 1 ]; then say browsers lacks "$need"
  else node "$cli" install $browsers >/dev/null 2>&1; left=$(absent); [ -z "$left" ] && say browsers installed "$need" || say browsers failed "$left"; fi
fi

have=$(codex --version 2>/dev/null | awk '{print $NF}')
if [ -z "$have" ] || [ -z "$codex" ] || [ "$have" = "$codex" ]; then say version ok "$have"
elif [ "$fill" != 1 ]; then say version lacks "Codex $codex, has $have"
# Only a run of this very copy waits: a background Codex with a copy of its own once held the update for ever.
elif for p in $(pgrep -x codex); do [ -n "$mac" ] && ps -o comm= -p "$p" || readlink "/proc/$p/exe"; done 2>/dev/null | grep -q "^$(npm root -g 2>/dev/null)/"; then say version waits "Codex $have, one runs"
# Only npm's own copy, where it is: `codex` itself may be this config's launcher, and a second copy would come before it.
elif [ ! -d "$(npm root -g 2>/dev/null)/@openai/codex" ]; then say version failed "Codex $have is not npm's here"
else
  npm install -g --no-fund --no-audit "@openai/codex@$codex" >/dev/null 2>&1; now=$(codex --version 2>/dev/null | awk '{print $NF}')
  if [ "$now" = "$codex" ]; then say version installed "Codex $have to $now"
  else npm install -g --no-fund --no-audit "@openai/codex@$have" >/dev/null 2>&1; say version failed "Codex $codex does not run, back on $(codex --version 2>/dev/null | awk '{print $NF}')"; fi
fi

if [ -n "$mac" ]; then
  entry() { [ -f "$HOME/Library/LaunchAgents/dev.dotagents.herdr-core.plist" ]; }
  if entry; then say start ok ""
  elif [ "$fill" = 1 ] && bash "$HOME/.agents/dotfiles/herdr-startup.sh" >/dev/null 2>&1 && entry; then say start installed "Herdr starts at a login"
  else say start lacks "bash ~/.agents/dotfiles/herdr-startup.sh"; fi
  exit 0
fi
case "$(systemctl --user show -p UnitFileState -p ActiveState "$timer" 2>/dev/null | sort | tr '\n' ' ')" in
  "ActiveState=active "*) say timer ok "" ;;
  *"UnitFileState=enabled "*) say timer lacks "$timer is set up and stopped; the next hourly pass starts it again" ;;
  *) say timer ok "not set up here" ;;
esac

# After a power loss nobody signs in: the terminals come back only when both of these stand.
if ! command -v hc >/dev/null 2>&1; then say start ok "no Herdr here"
else
  boots() { [ "$(systemctl --user is-enabled agents-herdr-start.service 2>/dev/null)" = enabled ]; }
  boots || { [ "$fill" = 1 ] && bash "$HOME/.agents/dotfiles/herdr-startup.sh" >/dev/null 2>&1; new=1; }
  if ! boots; then say start lacks "bash ~/.agents/dotfiles/herdr-startup.sh"
  elif [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != yes ]; then say start lacks "needs a password: sudo loginctl enable-linger $(id -un)"
  elif [ -n "${new:-}" ]; then say start installed "Herdr starts with the machine"
  else say start ok ""; fi
fi
"""


def programs():
    return " ".join(which for _, what, which in NEEDS if what == "programs").split()


def which(what):
    return next(row[2] for row in NEEDS if row[1] == what)


def codex_here(run=subprocess.run):
    """The release this machine runs; '' when it runs none, and then no machine's Codex is touched."""
    try:
        found = run(["codex", "--version"], capture_output=True, text=True, timeout=30).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return ""
    return found[-1] if found and re.fullmatch(r"\d+(?:\.\d+)+", found[-1]) else ""


def state_file():
    return Path(os.environ.get("AGENT_MACHINE_NEEDS_STATE") or HOME / "state/machine-needs.json")


def ask(names=(), fill=False, run=subprocess.run):
    """{machine: [(need, state, detail)]}, one machine after another: a pull and a browser are heavy for a small one."""
    import config_schema
    import machine_allocator
    words = ["1" if fill else "0", codex_here(run), config_schema.IMAGE, which("browsers"), which("timer"), *programs()]
    out = {}
    for m in machine_allocator.read_registry().get("machines", []):
        if m.get("local") or not m.get("ssh") or (m.get("audit") or {}).get("os", "linux") not in ("linux", "macos") \
                or names and m["name"] not in names or machine_allocator.closed(m):
            continue
        try:
            done = run([*machine_allocator.ssh_argv(m, timeout=10), "bash -ls " + " ".join(map(shlex.quote, words))],
                       input=SCRIPT, capture_output=True, text=True, timeout=1800 if fill else 120)
            rows = [tuple(line.split("|", 2)) for line in done.stdout.splitlines() if line.count("|") >= 2]
            out[m["name"]] = rows or [("answer", "failed", f"exit {done.returncode}")]
        except (OSError, ValueError, subprocess.SubprocessError) as why:
            out[m["name"]] = [("answer", "failed", type(why).__name__)]
    return out


def lines(found, states=("installed", "waits", "lacks", "failed")):
    return [f"{machine}: {need} {state}{': ' if detail.strip() else ''}{detail.strip()}"
            for machine, rows in found.items() for need, state, detail in rows if state in states]


def retry_gaps(root=HOME):
    """A server that got something new is asked again for every criterion it once left to the Mac."""
    git = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True).stdout.strip()
    if git and (Path(git) / GAPS).exists():
        (Path(git) / GAPS).unlink()


def nightly():
    """Fill each machine; a line for the log, one `machine-needs` row per machine, and what the next chat start tells. Never raises."""
    try:
        import config_home
        if not config_home.is_home()[0]:
            return "the home machine does it"
        found = ask(fill=True)
        import orchestrator_log
        for machine, rows in found.items():
            states = [state for _, state, _ in rows]
            orchestrator_log.signal("machine-needs", machine=machine, missing=states.count("lacks") + states.count("failed"),
                                    installed=states.count("installed"), waits=states.count("waits"))
        if any(state == "installed" and need != "version" for rows in found.values() for need, state, _ in rows):
            retry_gaps()
        path, left = state_file(), lines(found, ("lacks", "failed"))
        told = json.loads(path.read_text(encoding="utf-8")).get("told", []) if path.exists() else []
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"left": left, "told": [line for line in told if line in left]}, indent=1) + "\n", encoding="utf-8")
        return "; ".join(lines(found)) or "every machine has all it needs"
    except Exception as why:  # noqa: BLE001 - side work never stops the nightly run
        return f"failed: {type(why).__name__}"


def session_line():
    """What stays missing, told once per item; '' otherwise."""
    try:
        state = json.loads(state_file().read_text(encoding="utf-8"))
        new = [line for line in state["left"] if line not in state["told"]]
        if new:
            state_file().write_text(json.dumps({**state, "told": state["left"]}, indent=1) + "\n", encoding="utf-8")
        return ("MACHINES LACK (bin/machine_needs.py; do what needs no password, give Simon the rest as one step): " + "; ".join(new)) if new else ""
    except (OSError, ValueError, KeyError):
        return ""


def main(argv):
    if not argv or argv[0] not in ("check", "fill"):
        print(__doc__)
        return 2
    found = ask(argv[1:], fill=argv[0] == "fill")
    print("\n".join(lines(found)) or ("every machine has all it needs" if found else "no other Linux machine is registered or awake"))
    print("Mac only, never missing: " + ", ".join(MAC_ONLY))
    return int(bool(lines(found, ("lacks", "failed"))))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
