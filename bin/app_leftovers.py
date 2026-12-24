#!/usr/bin/env python3
"""What an app Simon removed leaves on the Mac: its folders, and its lines in SSH and tool configs.

MISSION: an app he removed is gone completely without him tidying up; an app he still has is never touched, and no file of
his own goes without him being told where it is.

bin/ended_sessions.py `sweep` runs it, so its dry run, its release switch (held) and its holding folder (HOLD, HOLD_D
days) are the same ones. macOS only.

  noticed    each sweep lists the installed apps. One missing in two sweeps at least a day apart is told once, with what
             its bundle id and cask point to, as a proposal for a record. Nothing moves for an app nobody recorded.
  recorded   only an app listed under `removedApps` in the untracked identity.local.json counts: name, bundleId, the
             day he removed it, its known folders, words that mark its config lines (`marks`), and optionally its
             Homebrew cask, whose maintained zap list adds the exact paths that carry the bundle id. A folder that
             merely looks like the app's is never touched.
  gone       no bundle with that name or id, no process of that name and no launch item. An unreadable list = not gone.
  folder     moves to HOLD, and is told once: where it lies and until when. It stays, and is told, when a git checkout in it
             has uncommitted or unpushed work, it holds a file saved nowhere else (one git ignores too), a file is newer
             than the removal day, a program has it open, or it is a shared or protected place. In the app's own storage
             under ~/Library only git checkouts are searched for such files: the rest there is written by the app.
  config     never edited: the file and line numbers are told in one line, for a person to delete.

  app_leftovers.py session-line    what a person should know or do, one line each (hooks/config-status.sh)
"""
import contextlib
import fcntl
import json
import os
import plistlib
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ended_sessions as ended  # noqa: E402

HOME = Path(os.path.realpath(os.path.expanduser("~")))
MAC = sys.platform == "darwin"
DAY = 86400
APP_DIRS = (Path("/Applications"), HOME / "Applications")
LAUNCH_DIRS = (HOME / "Library/LaunchAgents", Path("/Library/LaunchAgents"), Path("/Library/LaunchDaemons"))
LOCKED = (".ssh", ".aws", ".gnupg", ".agents", ".claude", ".codex")  # nothing in these is moved
SHARED = (".config", ".cache", ".local/share", ".local/state", ".local/bin", "Library/Mobile Documents", "Applications",
          "Desktop", "Documents", "Downloads", "Movies", "Music", "Pictures", "Public",
          *(f"Library/{d}" for d in ("Application Support", "Application Scripts", "Caches", "Containers", "Group Containers",
                                     "HTTPStorages", "LaunchAgents", "Logs", "Preferences", "Saved Application State", "WebKit")))
# ~/Library is "the top-level directory for any files that are not user data files" (Apple, File System Programming Guide). Containers
# and iCloud's Mobile Documents are left out: they hold a person's documents too.
STORAGE = tuple(f"Library/{d}" for d in ("Application Support", "Application Scripts", "Caches", "HTTPStorages", "Logs",
                                         "Preferences", "Saved Application State", "WebKit"))
SKIP = ("node_modules", ".cache", "Cache", "Caches", "__pycache__")
CONFIGS = (".ssh/config", ".ssh/config.d/*", ".zshrc", ".zprofile", ".zshenv", ".bashrc", ".bash_profile", ".profile",
           ".gitconfig", ".config/git/config", ".codex/config.toml", ".claude/settings.json", ".cursor/mcp.json")
BUNDLE_ID = re.compile(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")


def short(path) -> str:
    """The home folder as `~`, where a path starts: a folder in HOLD carries its old path inside its new one."""
    return re.sub(rf"(?<![\w.~/-]){re.escape(str(HOME))}/", "~/", str(path))


# ---------------------------------------------------------------- what the last sweeps know
def state_file() -> Path:
    return ended.MENTIONS.with_name("app-leftovers.json")


def load() -> dict:
    """{gone: {app: kept folders}, moved: [rows], apps: {bundle id: row}, proposed: {bundle id: row}}."""
    empty = {"gone": {}, "moved": [], "apps": {}, "proposed": {}}
    try:
        got = json.loads(state_file().read_text())
        return {k: got[k] if isinstance(got.get(k), type(v)) else v for k, v in empty.items()}
    except (OSError, ValueError, AttributeError):
        return empty


@contextlib.contextmanager
def state():
    """The record, one writer at a time: a session start marks a line as told while a sweep adds others."""
    import atomic_file
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        now = load()
        before = json.dumps(now, sort_keys=True)
        yield now
        if json.dumps(now, sort_keys=True) != before:
            atomic_file.write_text(path, json.dumps(now), mode=0o600)


# ---------------------------------------------------------------- the apps he recorded
def recorded() -> list:
    """The `removedApps` rows; an unreadable identity file lists none."""
    try:
        rows = json.loads(Path(os.environ.get("AGENT_IDENTITY_FILE") or HOME / ".agents" / "identity.local.json")
                          .read_text()).get("removedApps") or []
        return [r for r in rows if isinstance(r, dict)]
    except (OSError, ValueError, AttributeError, TypeError):
        return []


def removed_until(app: dict) -> float:
    """The end of the removal day. Raises ValueError on a row that does not say enough to act on."""
    if not str(app.get("name") or "").strip() or not BUNDLE_ID.fullmatch(str(app.get("bundleId") or "")):
        raise ValueError("its record needs a name and a bundle id")
    try:
        end = time.mktime(time.strptime(str(app.get("removed")), "%Y-%m-%d")) + 86400
    except ValueError:
        raise ValueError("its record needs the removal day as YYYY-MM-DD") from None
    if end - 86400 > time.time():
        raise ValueError("its removal day is in the future")
    return end


# ---------------------------------------------------------------- is it really gone
def spotlight(bundle: str) -> list:
    """Every bundle with this id that Spotlight knows, wherever it lies."""
    r = subprocess.run(["mdfind", f"kMDItemCFBundleIdentifier == '{bundle}'"], capture_output=True, text=True,
                       timeout=30, check=True, stdin=subprocess.DEVNULL)
    return r.stdout.split("\n")[:-1]


def plist(path) -> dict:
    try:
        with open(path, "rb") as fh:
            data = plistlib.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def bundles() -> list:
    """[(app bundle, its bundle id)] in the application folders and one folder down."""
    out = []
    for top in APP_DIRS:
        with contextlib.suppress(FileNotFoundError):
            os.listdir(top)  # glob hides a folder it may not read; this raises
            out += [(p, str(plist(p / "Contents/Info.plist").get("CFBundleIdentifier") or ""))
                    for p in (*top.glob("*.app"), *top.glob("*/*.app"))]
    return out


def still_here(app: dict) -> str:
    """Why this app does not count as uninstalled, '' when it neither runs nor stands installed."""
    import supervisor
    name, bundle = str(app["name"]).casefold(), str(app["bundleId"])
    for found, ident in bundles():
        if found.stem.casefold() == name or ident.casefold() == bundle.casefold():
            return f"still installed at {found}"
    known = spotlight(bundle)
    if known:
        return f"still installed at {known[0]}"
    running = {p["name"].casefold() for p in supervisor.ps_table().values()}
    if not running:
        raise OSError("the process list is unreadable")
    if any(p == name or p.startswith(name + " ") for p in running):
        return "still running"
    return ""


def launch_item(app: dict) -> str:
    """The login or launch item that still starts this app, '' when there is none. An item that cannot be read may be
    this app's, so it raises OSError and the app counts as not checked."""
    name, bundle = str(app["name"]).casefold(), str(app["bundleId"])
    for top in LAUNCH_DIRS:
        try:
            names = os.listdir(top)  # glob hides a folder it may not read; this raises
        except FileNotFoundError:
            continue
        for item in (top / n for n in sorted(names) if n.endswith(".plist")):
            row = plist(item)
            if not row:
                raise OSError(f"{short(item)} is unreadable")
            text = "\n".join(map(str, [item.name, row.get("Label"), row.get("Program"), *(row.get("ProgramArguments") or ())]))
            if bundle.casefold() in text.casefold() or f"/{name}.app/" in text.casefold():
                return str(item)
    return ""


# ---------------------------------------------------------------- its folders
def cask_paths(app: dict) -> list:
    """The exact paths in the zap list of the app's Homebrew cask that carry its bundle id; [] when it cannot be read."""
    cask = str(app.get("cask") or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9@+._-]*", cask):
        return []
    try:
        r = subprocess.run(["brew", "info", "--json=v2", "--cask", cask], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "HOMEBREW_NO_AUTO_UPDATE": "1"}, stdin=subprocess.DEVNULL)
        out = []
        for art in json.loads(r.stdout)["casks"][0]["artifacts"]:
            for step in art.get("zap") or ():
                for key in ("trash", "delete"):
                    out += [step[key]] if isinstance(step.get(key), str) else step.get(key) or []
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, IndexError, AttributeError, TypeError):
        return []
    return [p for p in out if app["bundleId"].casefold() in p.casefold() and not re.search(r"[*?\[]", p)]


def expand(path: str) -> Path:
    return Path(os.path.normpath(str(HOME / path[2:]) if path.startswith("~/") else path))


def folders(app: dict) -> list:
    """Its known paths that exist, a parent before what lies in it."""
    given = app.get("folders") if isinstance(app.get("folders"), list) else []
    return sorted(p for p in {expand(str(f)) for f in [*given, *cask_paths(app)]} if os.path.lexists(p))


def own_file(path: Path, repos: list, reaper) -> str:
    """The first file in this folder that a person or agent may have written and that is saved nowhere else, '' if none."""
    def mine(name):
        return bool(name) and not name.endswith("/") and not reaper.GENERATED_FILES.search(name) and not any(
            ended.inside(name, g) for g in reaper.GENERATED_PATHS)
    storage = any(ended.inside(str(path), str(HOME / d)) for d in STORAGE)
    if path.is_file():
        return "" if storage else str(path)
    for top in [*([] if storage else [path]), *repos]:  # only_here does not look into a checkout inside a checkout
        found = ended.only_here(top, mine, SKIP, reaper.GENERATED_DIRS)
        if found:
            return found
    return ""


def stays(path: Path, until: float, opened: set, reaper) -> str:
    """Why this folder is only told, '' when it may move."""
    inside = ended.inside
    if not inside(str(path), str(HOME)) or os.path.realpath(path) != str(path):
        return "not a plain path in the home folder"
    shared = [str(HOME / d) for d in (*SHARED, *LOCKED)] + [str(ended.HOLD), str(ended.KEEP)]
    if any(inside(s, str(path)) for s in shared) or any(inside(str(path), str(HOME / d)) for d in LOCKED):
        return "a shared or protected place"

    def unreadable(why):
        raise why
    for base, dirs, files in os.walk(path, onerror=unreadable):
        if {"HEAD"} <= set(files) and {"objects", "refs"} <= set(dirs) and Path(base).name != ".git" and "/.git/" not in base:
            return f"{base} is a bare git repository"
        for name in files:
            if name != ".DS_Store" and os.lstat(os.path.join(base, name)).st_mtime > until:
                return f"{os.path.join(base, name)} is newer than the removal"
    if path.is_file() and path.stat().st_mtime > until:
        return "newer than the removal"
    repos = ended.checkouts(path) if path.is_dir() else []
    for repo in repos:
        for link in Path(repo).glob(".git/worktrees/*/gitdir"):
            tree = link.read_text().strip()
            if os.path.lexists(tree) and not inside(os.path.realpath(tree), str(path)):
                return f"{repo} has a worktree elsewhere"
        why = ended.unsaved(repo)
        if why:
            return f"{repo}: {why}"
    own = own_file(path, repos, reaper)
    if own:
        return f"{own} is saved nowhere else"
    return "a program has it open" if ended.in_use(path, opened) else ""


# ---------------------------------------------------------------- its lines in shared configs
def entries(app: dict) -> dict:
    """{config file: [line numbers]} that name one of its folders, its bundle id or a recorded mark. Reads only, and
    never returns a line's text: these files can hold keys."""
    words = [str(app["bundleId"]), *(app.get("marks") if isinstance(app.get("marks"), list) else [])]
    for f in app.get("folders") if isinstance(app.get("folders"), list) else []:
        words += [str(expand(str(f)))] + [h + str(f)[1:] for h in ("~", "$HOME", "${HOME}") if str(f).startswith("~/")]
    words = [re.escape(w.rstrip("/")) for w in map(str, words) if w.strip("/ ")]
    named = re.compile(rf"(?<![\w.-])(?:{'|'.join(words)})(?![\w-]|\.\w)")
    out = {}
    for path in [p for c in CONFIGS for p in sorted(HOME.glob(c))]:
        try:
            hits = [n for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1) if named.search(line)]
        except OSError:
            continue
        if hits:
            out[str(path)] = hits
    return out


def tell(app: dict, kept: dict) -> str:
    """One line for the person, '' when nothing is left for one."""
    parts = []
    for path, lines in entries(app).items():
        more = f" and {len(lines) - 5} more" if len(lines) > 5 else ""
        parts.append(f"delete line{'s' * (len(lines) > 1)} {', '.join(map(str, lines[:5]))}{more} of {short(path)}")
    parts += [f"look at {short(path)} ({short(why)})" for path, why in kept.items() if os.path.lexists(path)]
    return f"{app['name']} is uninstalled but left something: {'; '.join(parts)}" if parts else ""


# ---------------------------------------------------------------- an app that vanished
def proposal(app: dict, since: float) -> str:
    """One line with what this app's bundle id and cask point to. It names paths and moves none."""
    ident, token = app["bundleId"], re.sub(r"[^a-z0-9]+", "-", app["name"].casefold()).strip("-")
    places = [f"~/{d}/{ident}" for d in (*STORAGE, "Library/Containers")]
    places += [f"~/Library/Preferences/{ident}.plist", f"~/Library/Saved Application State/{ident}.savedState"]
    left = sorted({short(p) for p in map(expand, [*places, *cask_paths({**app, "cask": token})]) if os.path.lexists(p)})
    try:
        item = launch_item(app)
    except OSError:
        item = ""
    return (f"{app['name']} ({ident}) is no longer installed since {time.strftime('%Y-%m-%d', time.localtime(since))}. "
            + (f"It left {', '.join(left)}" if left else "Nothing is left under its bundle id")
            + (f", and {short(item)} still starts it" if item else "")
            + ". Clean up after it? Say yes, and name any other folder it made.")


def notice(known: dict, now: float) -> dict:
    """Compare the installed apps with KNOWN (load()) and update it; {bundle id: line} for each app that was missing in
    two sweeps at least a day apart, so an update or an unmounted disk is no removal."""
    here = {i: p.stem for p, i in bundles() if BUNDLE_ID.fullmatch(i) and not i.startswith("com.apple.")}
    if not here:
        return {}  # an empty list is a folder that is not there, not a person who removed every app
    apps, proposed, new = known["apps"], known["proposed"], {}
    listed = {str(r.get("bundleId")).casefold() for r in recorded()}
    for ident, name in here.items():
        apps[ident] = {"name": name, "missing": None}
        proposed.pop(ident, None)
    for ident, row in list(apps.items()):
        if ident in here:
            continue
        if ident.casefold() in listed:
            del apps[ident]
            proposed.pop(ident, None)
        elif not row["missing"]:
            row["missing"] = now
        elif ident not in proposed and now - row["missing"] >= DAY:
            app = {"name": row["name"], "bundleId": ident}
            try:
                if still_here(app):
                    continue
            except (OSError, subprocess.SubprocessError):
                continue
            new[ident] = proposal(app, row["missing"])
            proposed[ident] = {"line": new[ident], "told": False}
    return new


# ---------------------------------------------------------------- the sweep
def hold(app: dict, path: Path, now: float) -> None:
    """Move one folder to the holding folder. Its row is written first, so a stopped sweep still tells where it is."""
    ended.HOLD.mkdir(mode=0o700, parents=True, exist_ok=True)
    batch = ended.HOLD / time.strftime("%Y%m%d%H%M%S", time.localtime(now))
    with state() as s:
        s["moved"].append({"app": app["name"], "path": str(path), "at": str(batch / str(path).strip("/")),
                           "until": now + ended.HOLD_D * DAY, "told": False})
    ended.discard(path, batch)


def sweep(reaper, dry: bool, now: float, opened: set, listed=None) -> dict:
    """{moved: [paths], kept: {path: why}, not_gone: {app: why}, tell: [lines], proposed: [lines]}; {} off the Mac.
    LISTED: {path: why it waits, '' when it goes} from this pass's own list; None when nobody asks for one."""
    if not MAC:
        return {}
    if not dry and ended.held():
        return {"held": ended.held()}
    out, gone, known = {"moved": [], "kept": {}, "not_gone": {}, "tell": [], "proposed": []}, {}, load()
    try:
        out["proposed"] = list(notice(known, now).values())
    except OSError as failed:
        known = None
        out["not_noticed"] = f"the application folders are unreadable ({type(failed).__name__})"
    for app in recorded():
        try:
            until = removed_until(app)
            why = still_here(app)
            item = "" if why else launch_item(app)
            why = why or (f"still started by {item}" if item else "")
        except (OSError, ValueError, subprocess.SubprocessError) as failed:
            why = f"not checked: {failed}"
        if why:
            out["not_gone"][str(app.get("name"))] = why
            continue
        kept = {}
        for path in folders(app):
            try:
                if not os.path.lexists(path):
                    continue  # went with its parent
                why = stays(path, until, opened, reaper) or (
                    "" if listed is None else listed.get(str(path), "not on this pass's list"))
                if not why and not dry:
                    hold(app, path, now)
            except OSError as failed:  # shutil.Error is one too
                why = f"could not be read or moved ({type(failed).__name__})"
            if why:
                kept[str(path)] = why
            else:
                out["moved"].append(str(path))
        gone[app["name"]] = kept
        out["kept"].update(kept)
        out["tell"] += [line for line in [tell(app, kept)] if line]
    if not dry:
        with state() as s:
            s["gone"] = gone
            s["moved"] = [row for row in s["moved"] if os.path.lexists(row["at"])]
            if known is not None:  # a line told since load() stays told
                s["apps"] = known["apps"]
                s["proposed"] = {i: s["proposed"].get(i, row) for i, row in known["proposed"].items()}
    return out


def session_line() -> list:
    """What a person should know now. A config line or folder that waits for him comes until it is dealt with; a folder
    that moved and an app that vanished come once."""
    if not state_file().exists():
        return []
    try:
        with state() as s:
            lines = [line for app in recorded() if app.get("name") in s["gone"]
                     for line in [tell(app, s["gone"][app["name"]])] if line]
            for row in s["moved"]:
                if not row["told"] and os.path.lexists(row["at"]):
                    day = time.strftime("%Y-%m-%d", time.localtime(row["until"]))
                    lines.append(f"{row['app']} is uninstalled, so {short(row['path'])} moved to {short(row['at'])}, kept "
                                 f"there until {day}. Say if you want it back.")
                    row["told"] = True
            for row in s["proposed"].values():
                if not row["told"]:
                    lines.append(row["line"])
                    row["told"] = True
            return lines
    except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error):
        return []


if __name__ == "__main__":
    if sys.argv[1:] != ["session-line"]:
        sys.exit(__doc__.strip())
    print("\n".join(session_line()))
