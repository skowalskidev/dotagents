#!/usr/bin/env python3
"""What an ended agent session leaves in the temp folders: its programs, its scratch folder and its repo clones.

MISSION: a machine's memory, swap and temp space are free for the next task without a person tidying up, and nothing
with an unknown owner or unsaved work is ever stopped or deleted.

bin/session-reaper.py runs `sweep` on every hourly tick, and at once while the machine is over LINE.

  owner      Claude Code names a scratch folder after the session id (scratch_number); a session with no live process
             has ended. A parked session or one waiting for a quota reset has not.
  program    a process group adopted by init whose cwd is in an ended session's scratch folder or in a repo clone in
             a temp folder that no live session's transcript names. A listening one (a preview) waits PREVIEW_H.
  folder     goes once nothing runs or has a file open in it, no git checkout in it has uncommitted or unpushed work,
             and it is idle: ENDED_H, or PRESSED_H over LINE when its temp folder lives in memory. A clone with such work moves to KEEP on the main disk.
             One that a live or paused session, a .context plan, a brief or a worker report names stays, and one with
             pictures, video, notes or data found nowhere else (OWN_FILE) always waits ENDED_H. The first real pass
             on a machine moves folders to HOLD on the main disk instead of deleting them; a later pass empties
             HOLD after HOLD_D days. While DELETES is off every pass moves and HOLD stays full.
  list       while DELETES is off a pass writes its own list first (LISTING): what goes with its reason, and what waits.
             It moves only what stands on it. A folder with files of its own (OWN_FILE, unsaved Git work) waits there
             until `read` names it, and waits again once something in it changes.
  app        what an app he removed left on the Mac: bin/app_leftovers.py, run at the end of each sweep.
  not mine   everything else is left to systemd-tmpfiles (10 days) and bin/state_retention.py; a program in a temp
             folder with no known owner is only reported.

It changes nothing on a machine Simon ruled out (`runs: ["none"]`, machine_allocator.ruled_out). A landing copies this
code to every machine but the registry stays on the home machine, so a remote sweeps only with the pass the home
machine's wake refreshes (session-reaper.py SWEEP_PASS): a dated yes that names that one machine. A ruled-out one never
gets it, so RELEASED = True that arrives there with the code, by its own git pull too, stops and deletes nothing.

  ended_sessions.py sweep [--dry-run]    print what goes, moves and stays, with memory, swap and temp use around it
  ended_sessions.py put-back PATH        return a folder from HOLD to where it was; refuses when something stands there
  ended_sessions.py read PATH...         these folders were read and may go; one that changes later waits again
  ended_sessions.py over                 the readings over LINE, one per line
"""
import hashlib
import json
import mmap
import os
import re
import shutil
import stat
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
HOME = Path(os.path.expanduser("~"))
PROJECTS = Path(os.environ.get("AGENT_CLAUDE_PROJECTS") or HOME / ".claude" / "projects")
SESSIONS = Path(os.environ.get("AGENT_CLAUDE_SESSIONS_DIR") or HOME / ".claude" / "sessions")
CODEX = HOME / ".codex" / "sessions"
PASS = Path(os.environ.get("AGENT_SWEEP_PASS") or HOME / ".config" / "agents" / "ended-sessions-sweep.pass")
PASS_S = 86400
MENTIONS = Path(os.environ.get("AGENT_SESSION_REAPER_STATE") or HOME / ".agents" / "state" / "session-reaper") / "mentions.json"
KEEP = Path(os.environ.get("AGENT_KEPT_DIR") or HOME / ".cache" / "agents-kept")
HOLD = Path(os.environ.get("AGENT_SWEEP_HOLD") or HOME / ".cache" / "agents-removed")
HOLD_D = 7
ENDED_H, PRESSED_H, PREVIEW_H, FILES_H = 12, 2, 48, 48
LINE = 0.80
LISTING, READ = "ended-sessions-list.json", "ended-sessions-read.json"  # beside MENTIONS
PUT_BACKS = "put-back.jsonl"  # beside MENTIONS: each folder returned from HOLD, the cleanup's wrong removals
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SCRATCH_PATH = re.compile(rb'"scratchpadDirectory":"[^"]*/s/(\d{12})/scratchpad"')
NOTES = HOME / ".local" / "state" / "agents"  # briefs/, worker-reports/ and resume-notes/
NOTE_TYPES = (".md", ".json", ".jsonl", ".html", ".txt")
BUILDS = ("node_modules", ".git", "Build", "Index.noindex", "SourcePackages")  # 1 GB of Xcode output here, no notes
# How text names a temp folder: a scratch folder's number, its older <project>/<session> form, or a name in /tmp.
MENTION = re.compile(rb"(?<!\d)\d{12}(?!\d)|claude-\d+/[^/\s\"'\\]+/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
                     rb"|/tmp/(?!claude-\d)[\w.-]+")
OVERLAP = 1024  # longer than any name MENTION finds (a folder name holds at most 255 bytes)
OWN_FILE = re.compile(r"\.(?:png|jpe?g|gif|webp|heic|svg|pdf|mp4|mov|webm|m4v|md|json|sql)$", re.I)
DEFAULT_NAME = re.compile(r"^tmp[a-z0-9_]{8}$")  # Python tempfile's own name


def scratch_number(sid: str) -> str:
    """The 12-digit folder Claude Code (2.1.355) gives a session under <tmp>/claude-<uid>/s/. Checked on 639 recorded
    pairs on three machines, 23 Dec 2026: 637 match. The other two get no owner here, so only the 7-day rule applies."""
    return str(int.from_bytes(hashlib.sha256(sid.encode()).digest()[:8], "big") % 10 ** 12).zfill(12)


def inside(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("/") + "/")


# ---------------------------------------------------------------- machine readings
def usage() -> dict:
    """{name: fraction used} for temp folders, memory and (Linux) swap; a reading that fails is left out."""
    out = {}
    for base in temp_roots():  # one on the main disk is the disk floor's (state_retention.below_floor)
        try:
            if os.stat(base).st_dev != os.stat(HOME).st_dev:
                u = shutil.disk_usage(base)
                out[str(base)] = (u.total - u.free) / u.total
        except (OSError, ZeroDivisionError):
            pass
    try:
        kb = {k: int(v.split()[0]) for k, v in (l.split(":", 1) for l in Path("/proc/meminfo").read_text().splitlines())}
        out["memory"] = 1 - kb["MemAvailable"] / kb["MemTotal"]
        if kb.get("SwapTotal"):
            out["swap"] = 1 - kb["SwapFree"] / kb["SwapTotal"]
    except (OSError, ValueError, KeyError):
        try:  # macOS grows swap as it needs it, so its own pressure level (1 normal, 2 warn, 4 critical) is the reading
            level = subprocess.run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], capture_output=True,
                                   text=True, timeout=5).stdout.strip()
            out["memory"] = {"1": 0.5, "2": 0.85, "4": 0.95}.get(level, 0.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {k: round(v, 3) for k, v in out.items()}


RELEASED = True  # the lists of every machine were reviewed on 23 Dec 2026
HOME_RELEASED = True  # the home machine has a switch of its own
DELETES = False  # until what the first passes hold is reviewed, every pass moves to HOLD and HOLD is never emptied


def held() -> str:
    """Why this machine may not sweep, '' when it may."""
    import config_home
    if not RELEASED:
        return "waiting for its dry run to be reviewed"
    try:
        if config_home.is_home()[0]:
            if not HOME_RELEASED:
                return "the home machine waits for its dry run to be reviewed"
            import machine_allocator
            registry = machine_allocator.read_registry()
            here = {n for m in registry["machines"] if m.get("local") for n in (m.get("name"), m.get("herdr"))}
            return "ruled out in the registry" if here & machine_allocator.ruled_out(registry) else ""
        return said_yes(PASS.read_text().partition("\n")[0])
    except (Exception, SystemExit) as why:  # noqa: BLE001 - no readable permission means none
        return f"no pass from the home machine ({type(why).__name__})"


def said_yes(line: str) -> str:
    """'' when the pass's first line is a yes from the home machine, given to this machine in the last PASS_S."""
    word, when, whom = [*line.split(" ", 2), "", "", ""][:3]
    try:
        me = Path("/etc/machine-id").read_text().strip()
    except OSError:
        me = socket.gethostname()
    if word != "yes" or whom != me:
        return "no yes from the home machine for this machine"
    return "" if -300 < time.time() - float(when) < PASS_S else "its pass from the home machine expired"


def over_line() -> dict:
    return {k: v for k, v in usage().items() if v > LINE}


# ---------------------------------------------------------------- who is alive
def live_sessions():
    """Session ids with a live Claude Code process, or None when the list is unreadable (then nothing has ended)."""
    out = set()
    try:
        files = list(SESSIONS.iterdir())
    except OSError:
        return None
    for f in files:
        if f.suffix != ".json":
            continue
        try:
            row = json.loads(f.read_text())
            os.kill(int(row["pid"]), 0)
        except PermissionError:
            pass  # alive, another user's
        except ProcessLookupError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            return None  # a half-written file may name a live session
        out.add(str(row.get("sessionId") or ""))
    return out - {""}


def paused_sessions() -> set:
    """Sessions stopped on purpose that will resume: parked ones and those waiting for a quota reset."""
    out = set()
    try:
        import session_park
        for row in session_park.parked_rows().values():
            out |= set(UUID.findall(json.dumps(row)))
        for f in (HOME / ".agents" / "state" / "quota" / "checkpoints").glob("*.json"):
            row = json.loads(f.read_text())
            if row.get("status") == "pending":
                out |= set(UUID.findall(str(row.get("session"))))
    except Exception:  # noqa: BLE001 - an unreadable record is handled by the caller as "keep"
        return None
    return out


WAITS_D = 7  # a stopped chat's note to come back holds its folder this long


def waiting_folders(now: float) -> list:
    """The folders of chats that were stopped on purpose and come back: parked ones and those waiting for a quota reset, each while its
    note is younger than WAITS_D days. None when a note can't be read: then nobody knows who still needs his folder."""
    import calendar
    import session_park
    parked, since = {}, now - WAITS_D * 86400
    try:
        ledger = session_park.ledger_path()
        for line in ledger.read_text().splitlines() if ledger.exists() else ():
            row = json.loads(line)
            if row.get("t") == "parked":  # a terminal's name is used again, so it can hold more than one parked chat
                parked.setdefault(row["address"], []).append((calendar.timegm(time.strptime(row["at"], "%Y-%m-%dT%H:%M:%SZ")), row["cwd"]))
            elif row.get("t") == "resumed" and parked.get(row["address"]):
                parked[row["address"]].pop()
        notes = [note for rows in parked.values() for note in rows]
        for f in (HOME / ".agents" / "state" / "quota" / "checkpoints").glob("*.json"):
            row = json.loads(f.read_text())
            if row.get("status") == "pending":
                notes.append((float(row["created_at"]), row["cwd"]))
        return [os.path.realpath(folder) for at, folder in notes if at > since and folder]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def transcripts() -> dict:
    """{session id: newest transcript path} of every Claude session of this user."""
    out = {}
    for f in PROJECTS.glob("*/*.jsonl"):
        if UUID.fullmatch(f.stem):
            out[f.stem] = f
    return out


def live_texts(live: set, known: dict, now: float) -> list:
    """The transcripts a live session writes: Claude's by id, Codex's by a write in the last day."""
    out = [known[s] for s in live if s in known]
    for day in range(3):
        for f in (CODEX / time.strftime("%Y/%m/%d", time.localtime(now - day * 86400))).glob("*.jsonl"):
            try:
                if now - f.stat().st_mtime < 86400:
                    out.append(f)
            except OSError:
                continue
    return out


def names_it(path: str, texts) -> bool:
    """True when one of these transcripts names this folder; an unreadable one counts as naming it. A memory map
    search: `grep` took 7 s per folder over this Mac's live transcripts, this takes 0.1."""
    for f in texts:
        try:
            with open(f, "rb") as fh:
                if os.fstat(fh.fileno()).st_size:
                    with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as text:
                        if text.find(path.encode()) >= 0:
                            return True
        except (OSError, ValueError):
            return True
    return False


def note_files(repos: list, worktrees) -> list:
    """The plans, briefs and worker reports on this machine: what a person or the next session still reads."""
    import session_park
    roots = {r for repo in repos for r in [repo, *(w.get("worktree", "") for w in worktrees(repo))] if r}
    out = []
    for top in [*(Path(r) / ".context" for r in sorted(roots)), session_park.notes_dir(),
                *(NOTES / d for d in ("briefs", "worker-reports", "resume-notes"))]:
        for base, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if d not in BUILDS]
            out += [Path(base) / f for f in files if f.endswith(NOTE_TYPES)]
    return [f for f in out if f.is_file()]


def found(text, start: int = 0) -> set:
    """The names MENTION finds in text from `start` on."""
    return {m.group().decode(errors="replace").rstrip(".") for m in MENTION.finditer(text, start)}


def mentions(files) -> set:
    """Every temp folder these files name, as mention_of() writes it. Raises OSError on a file it cannot read: what
    that file names is unknown, so the caller removes nothing. An unchanged file is not read again, and a .jsonl that
    only grew (a transcript; a live one over 1 GB) is read from where the last pass stopped. A replaced or shortened
    one, and every other kind of file, which is rewritten in place, is read whole."""
    import transcript_index
    try:
        known = json.loads(MENTIONS.read_text())
        known = known["files"] if known["pattern"] == MENTION.pattern.decode() else {}
    except (OSError, ValueError, KeyError, TypeError):
        known = {}
    seen, out = {}, set()
    for f in map(str, files):
        try:
            with open(f, "rb") as fh:
                at = os.fstat(fh.fileno())
                stamp = [at.st_size, at.st_mtime_ns]
                last = known.get(f) or [None, []]
                entry = [stamp, []]
                if last[0] == stamp:
                    entry = last
                elif at.st_size:
                    mark = last[2] if len(last) > 2 and f.endswith(".jsonl") else None
                    read = transcript_index.read_before(fh, mark) if mark and at.st_size > last[0][0] else 0
                    with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as text:
                        end = len(text)
                        names = found(text, max(0, read - OVERLAP))
                    entry = [stamp, sorted(names | set(last[1] if read else ())), transcript_index.mark(fh, end)]
        except FileNotFoundError:
            continue
        seen[f] = entry
        out.update(entry[1])
    try:
        import atomic_file
        MENTIONS.parent.mkdir(parents=True, exist_ok=True)
        atomic_file.write_text(MENTIONS, json.dumps({"pattern": MENTION.pattern.decode(), "files": seen}), mode=0o600)
    except OSError:
        pass  # the next pass reads every file again
    return out


def mention_of(path) -> str:
    """The words MENTION finds for this folder."""
    path = Path(path)
    if re.fullmatch(r"\d{12}", path.name):
        return path.name
    if UUID.fullmatch(path.name):
        return "/".join(path.parts[-3:])
    return "/tmp/" + path.name


def named_here(reaper, now: float) -> set:
    """What this machine's live and paused sessions, plans, briefs and reports name."""
    live, paused = live_sessions(), paused_sessions()
    if live is None or paused is None:
        raise OSError("the list of live or paused sessions is unreadable")
    return mentions([*live_texts(live | paused, transcripts(), now), *note_files(reaper.machine_repos(), reaper.worktrees)])


def home_names() -> set:
    """What the home machine's sessions, plans, briefs and reports name, sent along with the pass: most of them are
    written there about folders on the other machines. A pass with no list is an OSError, so nothing goes."""
    import config_home
    if config_home.is_home()[0]:
        return set()
    names = set(PASS.read_text().partition("\n")[2].split())
    if not names:
        raise OSError("the pass lists no names")
    return names


def only_here(path, mine=OWN_FILE.search, skip=("node_modules",), built=()) -> str:
    """The first picture, video, note or data file in the folder that no git remote has, '' when there is none. MINE
    decides by name which files count, SKIP names folders never looked in, BUILT those that git ignores as output."""
    for base, dirs, files in os.walk(path):
        if ".git" in dirs or ".git" in files:
            rc, extra = git(base, "ls-files", "--others", "-z")  # ignored files too: `git status` hides them
            files, dirs[:] = [f for f in extra.split("\0") if not {*skip, *built} & set(f.split("/")[:-1])], []
            if rc:
                return base
        for f in files:
            if mine(f):
                return os.path.join(base, f)
        dirs[:] = [d for d in dirs if d not in skip]
    return ""


# ---------------------------------------------------------------- what is in use
def open_paths():
    """Every cwd and open file of this user's processes, or None when that cannot be read."""
    out, proc = set(), Path("/proc/self/fd")
    if proc.is_dir():
        for p in Path("/proc").iterdir():
            if not p.name.isdigit() or int(p.name) == os.getpid():
                continue
            try:
                links = [p / "cwd", *(p / "fd").iterdir()]
            except OSError:
                continue  # ended, or another user's
            for link in links:
                try:
                    out.add(os.readlink(link))
                except OSError:
                    continue
        return out
    try:
        r = subprocess.run(["lsof", "-nP", "-u", str(os.getuid()), "-Fn"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {line[1:] for line in r.stdout.splitlines() if line.startswith("n/")} or None


def in_use(path, opened: set) -> bool:
    real = os.path.realpath(path)
    return any(inside(o, real) for o in opened)


def newest_write(path) -> float:
    newest = os.lstat(path).st_mtime
    for base, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                newest = max(newest, os.lstat(os.path.join(base, name)).st_mtime)
            except OSError:
                continue
    return newest


# ---------------------------------------------------------------- unsaved work
def git(cwd, *args, timeout=60):
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return r.returncode, r.stdout.strip()


def checkouts(path) -> list:
    """Every git repository at or under PATH, a bare one too, dependency folders aside."""
    found = []
    for base, dirs, files in os.walk(path):
        if ".git" in dirs or ".git" in files or ("HEAD" in files and "objects" in dirs and "refs" in dirs):
            found.append(base)
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
    return found


def beyond(repo, revs, heads, *more):
    """The commits REVS and MORE (options as --branches) reach and none of HEADS does, each with its parents; None when git can't say.
    A head this clone never fetched is passed over, so its commits only count as missing."""
    try:
        r = subprocess.run(["git", "-C", str(repo), "rev-list", "--parents", "--ignore-missing", "--stdin", *more], capture_output=True, text=True,
                           input="".join(f"{rev}\n" for rev in [*revs, *("^" + h for h in heads)]), timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None if r.returncode else [line.split() for line in r.stdout.splitlines()]


def left_behind(repo, heads):
    """The newest commits only this checkout's own HEAD log still names, in no branch, tag or kept ref here and in none of HEADS, what
    the remote has: they would go with the folder. A remote-tracking ref doesn't count, a prune drops it. None when git can't say."""
    rc, own = git(repo, "rev-parse", "--absolute-git-dir")
    try:
        log = "" if rc else Path(own, "logs", "HEAD").read_text(errors="replace")
    except FileNotFoundError:
        log = ""  # a bare clone keeps no log
    except OSError:
        rc = 1
    if rc:
        return None
    named = {oid for line in log.splitlines() for oid in line.split(" ", 2)[:2] if oid.strip("0")}
    rows = beyond(repo, sorted(named), heads, "--not", *(f"--exclude=refs/{own}/*" for own in ("remotes", "bisect", "worktree", "rewritten")), "--all") if named else []
    return None if rows is None else sorted({row[0] for row in rows} - {parent for row in rows for parent in row[1:]})


def unsaved(repo) -> str:
    """'' when everything in this checkout is committed and on its remote, else why not. The remote is asked now: a remote-tracking ref
    stays here when its branch is gone there. A pull request's head on the remote counts, so the clone of a merged PR whose branch
    was deleted is not kept for ever."""
    rc, facts = git(repo, "rev-parse", "--path-format=absolute", "--is-bare-repository", "--git-dir", "--git-common-dir")
    if rc or len(facts.splitlines()) != 3:
        return "its git state is unreadable"
    bare, own, common = facts.splitlines()
    linked = own != common  # a linked worktree: branches and stashes belong to its repository. A submodule has its own.
    if bare != "true":
        rc, changes = git(repo, "--no-optional-locks", "status", "--porcelain", timeout=120)
        if rc:
            return "its git state is unreadable"
        if changes:
            return "uncommitted changes"
    if not linked and git(repo, "stash", "list")[1]:
        return "a stash"
    if any(files for _, _, files in os.walk(Path(repo) / ".context")):
        return "notes in .context"  # git ignores the folder, so its plans and evidence show in no status
    head = git(repo, "rev-parse", "-q", "--verify", "HEAD")[1]
    rc, tips = (0, "") if linked else git(repo, "for-each-ref", "--format=%(objectname) %(*objectname)", "refs/heads", "refs/tags")  # a tag with a message, and its commit
    if rc:
        return "its commits are unreadable"
    refs = [*(["HEAD"] if head else []), *(["--branches", "--tags"] if tips else [])]
    if not refs:
        return ""  # a repo with no commit and no file
    rc, remote = git(repo, "ls-remote", "origin", timeout=60)
    ahead = beyond(repo, [r for r in refs if r == "HEAD"], {line.split()[0] for line in remote.splitlines()} if rc == 0 else (),
                   *(r for r in refs if r != "HEAD"))
    return "its commits are unreadable" if ahead is None else "unpushed commits" if ahead else ""


def owner(path) -> str:
    m = re.search(r"github\.com[:/]([^/]+)/[^/]+$", git(path, "config", "--get", "remote.origin.url")[1])
    return m.group(1).lower() if m else ""


def in_scope(repo) -> bool:
    """Only the config owner's and the work org's repos; every other owner's clone is left alone. An unreadable
    identity file leaves the work org out."""
    try:
        work = json.loads(Path(os.environ.get("AGENT_IDENTITY_FILE") or HOME / ".agents" / "identity.local.json")
                          .read_text()).get("workOrgMatch") or ""
    except (OSError, ValueError, AttributeError):
        work = ""
    return owner(repo) in {str(work).lower(), owner(os.environ.get("AGENT_CONFIG_REPO") or HOME / ".agents")} - {""}


def in_memory(path) -> bool:
    """True when this temp folder's files use up RAM, so deleting them sooner helps a full machine."""
    import agent_runtime
    return any(inside(str(path), str(b)) and agent_runtime.memory_backed(str(b)) for b in temp_roots())


def beside(name: str) -> Path:
    return MENTIONS.with_name(name)


def marks() -> dict:
    """{folder: its newest write when it was read}; an unreadable file marks nothing, so everything waits."""
    try:
        return {k: float(v) for k, v in json.loads(beside(READ).read_text()).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def unread(path) -> str:
    """While DELETES is off: what this folder holds that is found nowhere else, '' when nothing or once it was read."""
    if DELETES or marks().get(str(path), 0) >= newest_write(path):
        return ""
    return only_here(path) or next((f"{r} ({why})" for r in checkouts(path) for why in [unsaved(r)] if why), "")


def mark_read(paths) -> str:
    gone = [p for p in paths if not os.path.isdir(p)]
    if gone:
        raise SystemExit(f"no such folder: {', '.join(gone)}")
    import atomic_file
    beside(READ).parent.mkdir(parents=True, exist_ok=True)
    now = {os.path.realpath(p): newest_write(os.path.realpath(p)) for p in paths}
    kept = {p: t for p, t in marks().items() if os.path.isdir(p)}
    atomic_file.write_text(beside(READ), json.dumps({**kept, **now}, indent=1), mode=0o600)
    return "\n".join(f"may go: {p}" for p in now)


def discard(path, hold) -> None:
    """Delete a folder, or move it into the holding folder HOLD, which only this account can open."""
    if hold is None:
        shutil.rmtree(path)
        return
    HOLD.mkdir(mode=0o700, parents=True, exist_ok=True)
    Path(hold).mkdir(mode=0o700, exist_ok=True)
    for private in (HOLD, Path(hold)):
        private.chmod(0o700)
    dest = Path(hold) / str(path).strip("/")
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.move(str(path), str(dest))


def put_back(path) -> str:
    """Return a held folder to its place, the newest copy when two passes held one. Nothing is overwritten."""
    path = Path(path)
    held_copies = [c for c in (b / str(path).strip("/") for b in sorted(HOLD.glob("[0-9]" * 14))) if os.path.lexists(c)]
    if not held_copies:
        raise SystemExit(f"nothing held for {path}")
    if os.path.lexists(path):
        raise SystemExit(f"{path} exists already; its held copy stays at {held_copies[-1]}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.move(str(held_copies[-1]), str(path))
    try:
        beside(PUT_BACKS).parent.mkdir(parents=True, exist_ok=True)
        with open(beside(PUT_BACKS), "a") as f:
            f.write(json.dumps({"at": int(time.time()), "path": str(path)}) + "\n")
    except OSError:
        pass  # the count misses one; the folder is back either way
    return f"back: {path}"


def saved_files(folder) -> dict:
    """Read the full saved tree, including Git metadata; omit only the same rebuildable dependencies as copytree."""
    root, rows = Path(folder), {}
    def unreadable(error):
        raise error
    for base, dirs, files in os.walk(root, followlinks=False, onerror=unreadable):
        dirs[:] = sorted(d for d in dirs if d != "node_modules")
        for name in sorted([*dirs, *(f for f in files if f != "node_modules")]):
            path = Path(base) / name
            info = path.lstat()
            rel = str(path.relative_to(root))
            mode = stat.S_IMODE(info.st_mode)
            if path.is_symlink():
                rows[rel] = ("link", mode, os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                rows[rel] = ("directory", mode)
            elif stat.S_ISREG(info.st_mode):
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(65536), b""):
                        digest.update(chunk)
                rows[rel] = ("file", mode, digest.hexdigest())
            else:
                raise OSError("the saved tree contains a special file")
    return rows


def saved_copy_matches(source, saved) -> bool:
    """A readable exact copy before the original leaves; an error or a concurrent edit keeps the original."""
    try:
        # Borrowed object stores are not independent recovery copies.
        for root in map(Path, (source, saved)):
            gitdir = root / ".git"
            alternates = gitdir / "objects" / "info" / "alternates"
            if gitdir.is_symlink() or (alternates.exists() and alternates.read_bytes().strip()):
                return False
        before = saved_files(source)
        after = saved_files(saved)
        if any(kind[0] == "link" and key.startswith(".git/") for key, kind in before.items()):
            return False
        return before == after == saved_files(source)
    except (OSError, ValueError):
        return False


def drop(path, dry: bool, hold=None) -> tuple:
    """(what, reason) for one folder whose owner is gone: 'removed', 'moved' or 'kept'."""
    path, moved = Path(path), []
    for repo in checkouts(path):
        if owner(repo) and not in_scope(repo):
            return "kept", f"{repo}: another owner's repo"
        linked = Path(repo) / ".git" / "worktrees"
        if linked.is_dir() and any(linked.iterdir()):
            return "kept", f"{repo}: registered worktrees need the owning repository sweep"
        why = unsaved(repo)
        if why and (Path(repo) / ".git").is_file():
            return "kept", f"{repo}: {why}"  # a linked worktree: its repo's own sweep decides
        if why:
            moved.append((repo, why))
    for repo, why in moved:
        dest = KEEP / f"{time.strftime('%Y%m%d%H%M%S')}-{hashlib.sha1(repo.encode()).hexdigest()[:6]}-{Path(repo).name}"
        if not dry and os.path.isdir(repo):
            try:
                KEEP.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copytree(repo, dest, symlinks=True, ignore=shutil.ignore_patterns("node_modules"))
            except (OSError, shutil.Error) as failed:
                return "kept", f"{repo}: not copied to the main disk ({type(failed).__name__})"
            if (git(repo, "rev-parse", "HEAD") != git(dest, "rev-parse", "HEAD") or unsaved(dest) != why
                    or not saved_copy_matches(repo, dest)):
                return "kept", f"{repo}: saved copy {dest} differs or is unreadable; original retained"
            shutil.rmtree(repo, ignore_errors=True)  # its one home is KEEP now, never HOLD, which is emptied
    if not dry:
        for repo in checkouts(path) if hold is None else ():
            if (Path(repo) / ".git").is_file():
                git(repo, "worktree", "remove", "--force", repo)  # clean and pushed: also clears the main repo's record
        try:
            if path.exists():
                discard(path, hold)
        except (OSError, shutil.Error) as failed:
            return "kept", f"could not be removed ({type(failed).__name__})"
    return ("moved", "; ".join(f"{Path(r).name}: {w}" for r, w in moved)) if moved else ("removed", "")


def retained_owners(retained, owners):
    """Derive ownership in the existing report; never invent a session for an unowned clone or holding batch."""
    return {path: {
        "session": next((sid for folder, sid in owners.items() if inside(path, folder)), "unknown"),
        "responsible": "Config Orchestrator",
        "next": "identify the owner and resolve the retained reason before cleanup"}
        for path in retained}


def finish_held(batch, opened, now):
    """Finish only this reaper's aged holding batch; unique Git work must first have its verified KEEP copy."""
    if not DELETES:
        return "kept", "holding cleanup awaits review"
    batch = Path(batch)
    if batch.is_symlink() or batch.parent.resolve() != HOLD.resolve() or not re.fullmatch(r"\d{14}", batch.name):
        return "kept", "not an owned holding batch"
    try:
        created = time.mktime(time.strptime(batch.name, "%Y%m%d%H%M%S"))
    except ValueError:
        return "kept", "holding batch date is unreadable"
    if now - created <= HOLD_D * 86400 or now - newest_write(batch) < ENDED_H * 3600:
        return "kept", "holding or recent-write window"
    if in_use(str(batch), opened):
        return "kept", "a program runs or has a file open in the holding batch"
    return drop(batch, False)


# ---------------------------------------------------------------- folders
def temp_roots() -> list:
    given = os.environ.get("AGENT_TEMP_ROOTS")
    bases = given.split(os.pathsep) if given is not None else ["/tmp", "/var/tmp"]
    return sorted({Path(os.path.realpath(b)) for b in bases if b and os.path.isdir(b)})


def scratch_roots() -> list:
    given = os.environ.get("AGENT_SCRATCH_ROOTS")
    bases = given.split(os.pathsep) if given is not None else [str(b / f"claude-{os.getuid()}") for b in temp_roots()]
    return sorted({Path(os.path.realpath(b)) for b in bases if b and os.path.isdir(b)})


def scratch_folders(live: set, paused: set, known: dict) -> list:
    """[(folder, session id)] of ended sessions."""
    kept = set(live | paused)
    numbers = {scratch_number(s): s for s in known}
    used = {scratch_number(s) for s in kept}
    for sid in kept & set(known):  # a forked session writes where its own transcript says, whatever the rule gives
        try:
            with open(known[sid], "rb") as fh:
                used |= {m.decode() for m in SCRATCH_PATH.findall(fh.read(400_000))}
        except OSError:
            continue
    out = []
    for base in scratch_roots():
        for proj in base.iterdir():
            if proj.is_symlink() or not proj.is_dir():
                continue
            for d in proj.iterdir():
                sid = numbers.get(d.name) if proj.name == "s" else d.name
                if (d.is_symlink() or not d.is_dir() or sid not in known or sid in kept
                        or proj.name == "s" and d.name in used):
                    continue
                out.append((d, sid))
    return out


def clones() -> list:
    """Repo clones of our own repos directly in a temp folder."""
    out = []
    for base in temp_roots():
        for e in os.scandir(base):
            try:
                if (e.is_dir(follow_symlinks=False) and e.stat(follow_symlinks=False).st_uid == os.getuid()
                        and not DEFAULT_NAME.match(e.name) and os.path.lexists(os.path.join(e.path, ".git"))
                        and in_scope(e.path)):
                    out.append(Path(e.path))
            except OSError:
                continue
    return out


def leftovers_of_tools(opened: set, now: float, dry: bool, named=frozenset(), hold=None, listed=None) -> dict:
    """Linux agent boxes only: Python's default temp names. One with no file in it goes after PRESSED_H, one with
    files after FILES_H; a git repo or anything open stays. Every program's `tempfile` promises to remove its own.
    LISTED: the folders with files that this pass's own list names; None when nobody asks for a list."""
    out = {"removed": 0, "bytes": 0, "with_files": [], "waits": {}}
    if sys.platform == "darwin" and "AGENT_TEMP_ROOTS" not in os.environ:
        return out
    busy = {o for o in opened if any(inside(o, str(b)) for b in temp_roots())}
    for base in temp_roots():
        for e in list(os.scandir(base)):
            try:
                if (not DEFAULT_NAME.match(e.name) or mention_of(e.path) in named or not e.is_dir(follow_symlinks=False)
                        or e.stat(follow_symlinks=False).st_uid != os.getuid() or in_use(e.path, busy)):
                    continue
                size, files, repo = 0, 0, False
                for where, dirs, names in os.walk(e.path):
                    repo = repo or ".git" in dirs or ".git" in names
                    files += len(names)
                    size += sum(os.lstat(os.path.join(where, n)).st_size for n in names)
                if repo or now - newest_write(e.path) < (FILES_H if files else PRESSED_H) * 3600:
                    continue
                if files and (held_file := unread(e.path)):
                    out["waits"][e.path] = held_file
                    continue
                if files and listed is not None and e.path not in listed:
                    continue
                if not dry:
                    discard(e.path, hold if files else None)  # one with no file in it loses nothing
                out["removed"] += 1
                out["with_files"] += [e.path] if files else []
                out["bytes"] += size
            except (OSError, shutil.Error):
                continue
    return out


# ---------------------------------------------------------------- programs
def etimes() -> dict:
    """{pid: seconds since start} from ps's [[dd-]hh:]mm:ss, the form both systems print."""
    out = {}
    for line in subprocess.run(["ps", "-A", "-o", "pid=,etime="], capture_output=True, text=True, timeout=20).stdout.splitlines():
        pid, _, text = line.strip().partition(" ")
        days, _, clock = text.strip().rpartition("-")
        parts = [int(x) for x in clock.split(":")] if re.fullmatch(r"[\d:]+", clock) else []
        if pid.isdigit() and parts:
            out[int(pid)] = int(days or 0) * 86400 + sum(v * 60 ** i for i, v in enumerate(reversed(parts)))
    return out


def listening() -> dict:
    """{pid: {ports}} of this user's TCP listeners; None when unreadable (then every program is kept)."""
    try:
        r = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out, pid = {}, None
    for line in r.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid:
            out.setdefault(pid, set()).add(line.rsplit(":", 1)[-1])
    return out


def phone_ports() -> set:
    """Ports the shared registry holds for a phone preview; None when it cannot be read."""
    try:
        r = subprocess.run(["bash", str(Path(__file__).resolve().parent / "port-registry.sh"), "list", "--tsv"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode:
        return None
    return {line.split("\t")[0] for line in r.stdout.splitlines() if "phone" in line.lower()}


def started_by(folder: str, since: float, live: set, known: dict) -> bool:
    """True when an ended session of one of our repos named this folder after `since`: the record of who started a
    program in a temp folder that is no clone. Its folder may hold unsaved files, so only the program goes."""
    for sid, f in known.items():
        if sid in live or f.stat().st_mtime < since or not names_it(folder, [f]):
            continue
        with open(f, "rb") as fh:
            cwd = re.search(rb'"cwd":"([^"]+)"', fh.read(400_000))
        if cwd and os.path.isdir(cwd[1].decode()) and in_scope(cwd[1].decode()):
            return True
    return False


def programs(reaper, homes: dict, known_homes: list, now: float, pressed: bool, dry: bool, live=frozenset(),
             known=None, texts=()) -> dict:
    """Stop the programs left in HOMES ({folder: newest write}); report, never stop, one whose owner is unknown."""
    import session_park
    import supervisor
    procs, cwds = supervisor.ps_table(), reaper.pid_cwds()
    ports, phones = listening(), phone_ports()
    if not procs or cwds is None or ports is None or phones is None:
        return {"skipped": "process, cwd, port or preview list unavailable"}
    try:
        leases, held = session_park.capacity_holds()
    except Exception as e:  # noqa: BLE001 - unreadable capacity state stops nothing
        return {"skipped": f"capacity state unreadable: {type(e).__name__}"}
    age, homes = etimes(), dict(homes)
    top = {p["pid"] for p in procs.values() if p["name"] in reaper.INIT_NAMES} | {1}
    loose = {}  # pid -> temp folder of an adopted program outside every known folder
    for p in procs.values():
        cwd = cwds.get(p["pid"], "")
        base = next((str(b) for b in temp_roots() if inside(cwd, str(b)) and cwd != str(b)), "")
        if base and p["ppid"] in top and not any(inside(cwd, w) for w in (*homes, *known_homes)):
            loose[p["pid"]] = os.path.join(base, os.path.relpath(cwd, base).split(os.sep)[0])
    import state_retention
    ours = tuple(state_retention.temp_prefixes())  # the folder names our own test files make
    for pid, folder in list(loose.items()):
        if folder not in homes and names_it(folder, texts):
            del loose[pid]  # a live session's
        elif (folder in homes or os.path.basename(folder).startswith(ours)
              or started_by(folder, now - age.get(pid, 0) - 3600, set(live), known or {})):
            homes[folder] = newest_write(folder)
            del loose[pid]
    listed = sorted(map(str, homes), key=len, reverse=True)
    stop, kept = reaper.orphan_server_groups("/", procs, cwds, listed, held, leases, lambda w: 0, now)
    ready = []
    for g in stop:
        mine = set().union(*(ports.get(p, set()) for p in g["members"]))
        limit = PREVIEW_H if mine else PRESSED_H if pressed else ENDED_H
        idle = min([now - homes[g["worktree"]], *(age.get(p, 0) for p in g["members"])]) / 3600
        if mine & phones:
            kept[g["pgid"]] = f"{g['worktree']}: a phone preview"
        elif idle < limit:
            kept[g["pgid"]] = f"{g['worktree']}: {'preview' if mine else 'program'} idle {idle:.0f} h of {limit} h"
        else:
            ready.append(g)
    out = reaper.stop_groups(ready, kept, dry)
    unknown = {str(pid): f"{procs[pid]['name']} in {cwds[pid]}" for pid in loose}
    if unknown:
        out["unknown_owner"] = unknown
    return out


# ---------------------------------------------------------------- the sweep
def app_pass(reaper, dry: bool, now: float, opened: set, listed=None) -> dict:
    try:
        import app_leftovers  # an app he removed: same switch, same holding folder
        return app_leftovers.sweep(reaper, dry, now, opened, listed)
    except Exception as e:  # noqa: BLE001 - this part never stops the sweep
        return {"skipped": type(e).__name__}


def write_list(now: float, go: list, waits: dict) -> None:
    """This pass's own list, written before its first move."""
    import atomic_file

    def row(path):
        files = [os.path.join(b, f) for b, _, fs in os.walk(path) for f in fs] if os.path.isdir(path) else [path]
        return {"path": path, "files": len(files), "bytes": sum(os.lstat(f).st_size for f in files if os.path.lexists(f)),
                "last_write": int(newest_write(path))}
    beside(LISTING).parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(beside(LISTING), json.dumps({
        "at": int(now), "goes": [{**row(p), "why": "ended, idle, closed, nothing of its own or read"} for p in go],
        "waits": [{**row(p), "holds": why} for p, why in waits.items()]}, indent=1), mode=0o600)


NAMED = "a live session, plan, brief or report names it"


def sweep(reaper, dry: bool = False, now: float = None) -> dict:
    now = time.time() if now is None else now
    if not dry and held():
        return {"held": held()}
    out = {"before": usage(), "programs": {}, "removed": [], "moved": {}, "kept": {}, "bytes": 0}
    live, paused = live_sessions(), paused_sessions()
    if live is None or paused is None:
        return {**out, "skipped": "the list of live or paused sessions is unreadable"}
    pressed, known = bool(over_line()), transcripts()
    texts = live_texts(live | paused, known, now)
    try:
        named = named_here(reaper, now) | home_names()
    except OSError as why:
        return {**out, "skipped": f"a session, plan or report is unreadable ({type(why).__name__})"}
    folders, claimed, session = {}, [], {}
    for d, sid in scratch_folders(live, paused, known):
        session[str(d)] = sid
        if mention_of(d) in named:
            out["kept"][str(d)] = NAMED
        else:
            folders[str(d)] = max(newest_write(d), known[sid].stat().st_mtime)
    for d in clones():
        if mention_of(d) in named:
            claimed.append(str(d))
            out["kept"][str(d)] = NAMED
        else:
            folders[str(d)] = newest_write(d)
    homes = {os.path.realpath(p): t for p, t in folders.items()}
    own = [str(d) for b in scratch_roots() for d in b.iterdir()]  # a live session's scratch folder is never loose
    out["programs"] = programs(reaper, homes, claimed + own, now, pressed, dry, live | paused, known, texts)
    opened = open_paths()
    if opened is None:
        return {**out, "skipped": "open files unreadable, so no folder was removed"}
    first = MENTIONS.with_name("ended-sessions-first-pass")
    hold = None if dry or DELETES and first.exists() else HOLD / time.strftime("%Y%m%d%H%M%S", time.localtime(now))
    out["held_in"] = str(hold or "")
    young = {path for path, last in folders.items() if now - last < PRESSED_H * 3600 or now - last < ENDED_H * 3600 and (
        not pressed or not in_memory(path) or only_here(path))}
    busy = {path for path in folders if path not in young and in_use(path, opened)}
    new = {path: held_file for path in folders if path not in young | busy for held_file in [unread(path)] if held_file}
    # A session counts as one: while one of its folders stays, all of them stay (asked before any of them moves).
    refused = {path for path in session if path in folders and path not in {*young, *busy, *new} and drop(path, True)[0] == "kept"}
    stays = {session[path] for path in {*out["kept"], *young, *busy, *new, *refused} if path in session}
    go = []
    for path in folders:
        if path in young:
            continue
        if path in new:
            out["kept"][path] = f"waits to be read, it holds files of its own: {new[path]}"
        elif path not in busy | refused and session.get(path) in stays:
            out["kept"][path] = "another folder of this session stays"
        elif path in busy:
            out["kept"][path] = "a program runs or has a file open in it"
        else:
            go.append(path)
    tools, apps = leftovers_of_tools(opened, now, True, named), app_pass(reaper, True, now, opened)
    listed = {p: unread(p) for p in apps.get("moved") or []}
    waits = {**new, **tools["waits"], **{p: why for p, why in listed.items() if why}}
    if not dry and not DELETES:
        try:
            write_list(now, [*go, *tools["with_files"], *(p for p, why in listed.items() if not why)], waits)
        except OSError as failed:
            return {**out, "skipped": f"its list could not be written ({type(failed).__name__}), so nothing moved"}
    for path in go:
        size = sum(os.lstat(os.path.join(b, f)).st_size for b, _, fs in os.walk(path) for f in fs
                   if os.path.lexists(os.path.join(b, f)))
        if newest_write(path) > folders[path]:
            out["kept"][path] = "written to during the sweep"
            continue
        what, why = drop(path, dry, hold)
        if what == "removed":
            out["removed"].append(path)
        else:
            out[what][path] = why
        out["bytes"] += size if what != "kept" else 0
    out["tool_temp"] = tools if dry else leftovers_of_tools(opened, now, False, named, hold, set(tools["with_files"]))
    out["apps"] = apps if dry else app_pass(reaper, False, now, opened, listed)
    if not dry:
        first.parent.mkdir(parents=True, exist_ok=True)
        first.touch()
        for batch in HOLD.glob("[0-9]" * 14) if DELETES else ():
            what, why = finish_held(batch, opened, now)
            if what == "removed":
                out["removed"].append(str(batch))
            elif what == "moved":
                out["moved"][str(batch)] = why
            elif why != "holding or recent-write window":
                out["kept"][str(batch)] = why
    out["retained_owners"] = retained_owners(out["kept"], session)
    out["after"] = usage()
    return out


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["over"]:
        print("\n".join(f"{k} {v:.0%}" for k, v in over_line().items()))
        return 0
    if args[:1] == ["put-back"] and len(args) == 2:
        print(put_back(args[1]))
        return 0
    if args[:1] == ["read"] and args[1:]:
        print(mark_read(args[1:]))
        return 0
    if args[:1] != ["sweep"]:
        print(__doc__.strip())
        return 2
    import importlib.util
    spec = importlib.util.spec_from_file_location("_session_reaper", Path(__file__).resolve().parent / "session-reaper.py")
    reaper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reaper)
    print(json.dumps(sweep(reaper, "--dry-run" in args), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
