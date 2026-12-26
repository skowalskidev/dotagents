#!/usr/bin/env python3
"""Keep the tools and repos this config builds on current, from the existing nightly run.

The manifests already exist and stay the one list each (no second inventory):
- dotfiles/Brewfile: Homebrew formulae (`brew bundle list`) and casks, checked with `brew outdated`.
- bin/install-third-party-skills.sh PACKS: the skill repos, fast-forwarded by that script itself.
- `<name>_version=X  # deps: github <owner>/<repo>` pins in tracked files: release-pinned downloads.
Herdr has its own updater (bin/herdr_update.py) and Claude Code its native one (references/agent-hosts.md).

Every new stable release goes in by itself, a major one too, and the config tests that name the tool run after it.
Two things stop one, and both are a repair for an agent, never a question for Simon: the release notes say that a
command, flag or key is gone which this config uses, or a test that passed before fails after. A cask a live process
runs from waits for the next night, because the upgrade deletes the folder that process still loads helpers from; so
does a `# deps: rolling` entry (Codex: a minor every few days) while the notes of a skipped release can't be read.
Pin bumps are handed to the nightly agent, which lands each through bin/config-land-check.py like any config change.

A project is never upgraded from here. Its Node line comes up once, as a suggestion for Simon, when Node's own schedule
ends that line's support within SOON days (project-line, run at session start in the project's folder).

Usage: deps_update.py check | nightly | repairs | upgrade <name> | keep <name> | project-line [folder]
(upgrade does it now, after a repair; keep is Simon's word to stay at this version until the release after the new one.)
"""
# mainstream: {"capability":"config-deps-current","option":"Homebrew/brew","selected":"Homebrew/brew","adoption":{"kind":"stars","value":50612,"source":"https://github.com/Homebrew/brew"},"maintenance":{"at":"2026-12-11","source":"https://github.com/Homebrew/brew/releases","event":"Homebrew 7.0.21 released 2026-12-11"},"decision":{"kind":"extend"}}
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
BREAKING = re.compile(r"breaking[ _-]?change|\bBREAKING\b|backwards?[- ]incompatible|no longer supported|"
                      r"\bremoved\b.*\b(flags?|options?|commands?|support)\b", re.I)
GONE = re.compile(r"\b(?:removed?|removes|dropped|renamed?)\b", re.I)
HEADING = re.compile(r"^\s*(?:#+\s|\*\*[^*]+\*\*:?\s*$)")
NAMED = re.compile(r"`([^`\n]+)`|(?<![\w-])(--[a-z][\w-]+)")
PIN = re.compile(r"^\s*(?:export\s+)?(\w+?)_version=[\"']?v?([\w.\-]+)[\"']?\s*#\s*deps:\s*github\s+([\w.\-]+/[\w.\-]+)",
                 re.M)
GITHUB = re.compile(r"github\.com/([\w.\-]+)/([\w.\-]+?)(?:\.git)?(?:/|$)")
CASK = re.compile(r'^\s*cask\s+"([\w@+.\-/]+)"(.*)$', re.M)
RELEASE_TAG = re.compile(r"/releases/download/([^/]+)/")
BREWFILE = CODE / "dotfiles" / "Brewfile"
MAX_TESTS = 5
NODE_SCHEDULE = "https://raw.githubusercontent.com/nodejs/Release/main/schedule.json"
SOON = 183  # days of support left; half a year is time to move a project without a rush


def state_dir() -> Path:
    return Path(os.environ.get("AGENT_DEPS_UPDATE_STATE") or Path.home() / ".agents/state/deps-update")


def sh(*cmd, timeout=600, cwd=None, err=False):
    """(exit code, stdout; plus stderr when err). A missing binary or timeout is a failed call, never an exception."""
    try:
        p = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return p.returncode, p.stdout + (p.stderr if err else "")
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except OSError as e:
        return 127, str(e)


def casks(brewfile: Path = BREWFILE) -> dict:
    """{cask name: is it marked `# deps: rolling`} from the Brewfile."""
    try:
        return {name: "deps: rolling" in rest for name, rest in CASK.findall(brewfile.read_text())}
    except OSError:
        return {}


def kind(name: str) -> str:
    return "--cask" if name in casks() else "--formula"


def in_use(name: str) -> bool:
    """A live process runs from this cask's folder. Names only, never arguments; an unreadable list counts as in use."""
    if kind(name) != "--cask":
        return False
    code, prefix = sh("brew", "--prefix", timeout=60)
    listed, out = sh("ps", "-axo", "comm=", timeout=60)
    folder = f"{prefix.strip()}/Caskroom/{name}/"
    # ps names the path that was executed: Homebrew's link into the folder, or a bare name, is the same program.
    return bool(code or listed) or any(line == name or line.startswith(folder) or os.path.realpath(line).startswith(folder)
                                       for line in map(str.strip, out.splitlines()) if line)


def brew_upgrade(name: str) -> str:
    """'' on success, else the failed line with the tail of brew's own output, so the cause shows without a rerun."""
    code, out = sh("brew", "upgrade", kind(name), name, timeout=1800, err=True)
    if not code:
        return ""
    tail = " | ".join(line.strip() for line in out.strip().splitlines()[-3:] if line.strip())[:300]
    return f"brew upgrade failed (exit {code}): {tail or 'no output'}"


def numbers(version: str) -> list:
    return [int(n) for n in re.findall(r"\d+", version.split("_")[0])[:3]]


def is_major(old: str, new: str, rolling: bool = False) -> bool:
    """Semver: the first number changes; on 0.x the second one does too, unless the entry is rolling."""
    a, b = numbers(old), numbers(new)
    if not a or not b:
        return True  # an unparseable version is held as breaking, never guessed
    if a[0] != b[0]:
        return True
    return not rolling and a[0] == 0 and len(a) > 1 and len(b) > 1 and a[1] != b[1]


def release_notes(repo: str, version: str, tag: str = "") -> str:
    """The GitHub release body for the version (its download's tag, v<ver> or <ver>); '' when none is published."""
    plain = version.split("_")[0]
    for tag in ([tag] if tag else []) + [f"v{plain}", plain]:
        code, out = sh("gh", "api", f"repos/{repo}/releases/tags/{tag}", "--jq", ".body", timeout=60)
        if code == 0:
            return out
    return ""


def notes_between(repo: str, old: str, new: str, tag: str) -> tuple:
    """(notes of every stable release after `old` up to `new`, the first one that cannot be read or ''). A rolling entry
    has no other check before its upgrade, and it can wait nights while in use, so a jump skips releases."""
    plain = new.split("_")[0]
    prefix = tag[:-len(plain)] if tag.endswith(plain) else "v"
    code, out = sh("gh", "api", "--paginate", f"repos/{repo}/git/matching-refs/tags/{prefix}", "--jq", ".[].ref", timeout=120)
    if code:
        return "", "the release list"
    versions = {m[1] for m in re.finditer(r"^refs/tags/" + re.escape(prefix) + r"(\d+(?:\.\d+)+)$", out, re.M)}
    bodies = []
    for version in sorted((v for v in versions | {plain} if numbers(old) < numbers(v) <= numbers(new)), key=numbers):
        code, body = sh("gh", "api", f"repos/{repo}/releases/tags/{prefix}{version}", "--jq", ".body", timeout=60, err=True)
        if code and ("HTTP 404" not in body or version == plain):
            return "\n".join(bodies), version
        bodies.append("" if code else body)  # a tag without a release has no notes to read
    return "\n".join(bodies), ""


def breaking_reason(old: str, new: str, notes: str, rolling: bool = False) -> str:
    if is_major(old, new, rolling):
        return f"major {old} -> {new}"
    if BREAKING.search(notes or ""):
        line = next(ln.strip() for ln in notes.splitlines() if BREAKING.search(ln))
        return f"release notes: {line[:120]}"
    return ""


def brew_repo(name: str) -> tuple:
    """(GitHub owner/repo, release tag its download names); ('', '') when brew cannot say."""
    code, out = sh("brew", "info", "--json=v2", kind(name), name, timeout=120)
    if code:
        return "", ""
    try:
        data = json.loads(out)
        f = (data.get("casks") or data.get("formulae"))[0]
    except (ValueError, TypeError, IndexError):
        return "", ""
    urls = f.get("urls") or {}
    links = (f.get("homepage") or "", f.get("url") or "", (urls.get("stable") or {}).get("url") or "",
             (urls.get("head") or {}).get("url") or "")
    tag = next((m.group(1) for m in map(RELEASE_TAG.search, links) if m), "")
    return next((f"{m.group(1)}/{m.group(2)}" for m in map(GITHUB.search, links) if m), ""), tag


def brew_outdated(brewfile: Path) -> list:
    """[{name, old, new, pinned}] for the Brewfile's formulae and casks with a newer stable version."""
    code, out = sh("brew", "bundle", "list", "--file", str(brewfile), "--formula", timeout=300)
    names = [n.strip() for n in out.splitlines() if re.fullmatch(r"[\w@+.\-/]+", n.strip())] if code == 0 else []
    rows = []
    for flag, key, wanted in (("--formula", "formulae", names), ("--cask", "casks", list(casks(brewfile)))):
        if not wanted:
            continue
        code, out = sh("brew", "outdated", "--json=v2", flag, *wanted, timeout=300)
        try:
            rows += json.loads(out).get(key, [])
        except ValueError:
            continue
    return [{"name": r["name"], "old": (r.get("installed_versions") or ["?"])[-1], "new": r["current_version"],
             "pinned": bool(r.get("pinned"))} for r in rows]


def tests_for(name: str, root: Path = CODE) -> list:
    """The config's own test files that name the tool, at most MAX_TESTS."""
    word = re.compile(r"\b%s\b" % re.escape(name.split("/")[-1].split("@")[0]))
    found = []
    for folder in ("bin", "hooks", "dotfiles"):
        for path in sorted((root / folder).glob("*.test.*")):
            try:
                if word.search(path.read_text(errors="ignore")):
                    found.append(path)
            except OSError:
                continue
    return found[:MAX_TESTS]


def run_test(path: Path) -> bool:
    cmd = ["/usr/bin/python3", str(path)] if path.suffix == ".py" else ["bash", str(path)]
    return sh(*cmd, timeout=900, cwd=str(path.parent.parent))[0] == 0


def named_as_gone(notes: str) -> list:
    """The commands, flags and keys that the notes call removed or changed: named in such a sentence, or anywhere under a
    heading about breaking changes. A plain word (`true`) names nothing that can be looked for."""
    found, under = [], False
    for line in (notes or "").splitlines():
        if HEADING.match(line):
            under = bool(BREAKING.search(line))
        for sentence in [line] if under else re.split(r"(?<=[.;])\s", line):
            if under or BREAKING.search(sentence) or GONE.search(sentence):
                found += [a or b for a, b in NAMED.findall(sentence) if len(a or b) > 3 and re.search(r"[-_. ]", a or b)]
    return list(dict.fromkeys(found))


def used(name: str, notes: str, root: Path = CODE) -> str:
    """'<what> in <file>' for the first thing the notes call gone that a file of this config naming the tool still uses."""
    gone = named_as_gone(notes)
    if not gone:
        return ""
    tool = name.split("/")[-1].split("@")[0]
    code, out = sh("git", "-C", str(root), "grep", "-lwF", "-e", tool, "--", "bin", "hooks", "dotfiles", "skills", timeout=60)
    for rel in out.splitlines() if code == 0 else []:
        if Path(rel).name.startswith("deps_update"):
            continue  # its own examples
        try:
            text = (root / rel).read_text(errors="ignore")
        except OSError:
            continue
        for what in gone:  # `codex cloud` is also ["codex", "cloud"]
            if re.search(r"(?<![\w-])" + r"[\"',\s]+".join(map(re.escape, what.split())) + r"(?![\w-])", text):
                return f"`{what}` in {rel}"
    return ""


def pins(root: Path = CODE) -> list:
    """[{file, name, old, new, repo, breaking}] for annotated release pins with a newer latest release."""
    code, out = sh("git", "-C", str(root), "ls-files", timeout=60)
    rows = []
    for rel in out.splitlines() if code == 0 else []:
        path = root / rel
        if path.suffix not in (".sh", ".py", ".zsh") or not path.is_file():
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        for name, old, repo in PIN.findall(text):
            c, tag = sh("gh", "api", f"repos/{repo}/releases/latest", "--jq", ".tag_name", timeout=60)
            new = tag.strip().lstrip("v")
            if c == 0 and new and numbers(new) > numbers(old):
                rows.append({"file": rel, "name": name, "old": old, "new": new, "repo": repo,
                             "breaking": breaking_reason(old, new, release_notes(repo, new))})
    return rows


def decide_and_apply(item: dict, apply: bool) -> dict:
    """One Brewfile entry: upgraded and tested, deferred while in use, or held because the config uses what is gone."""
    kept = _kept().get(item["name"])
    if item["pinned"] and kept in (None, item["new"]):
        return {**item, "status": "held", "reason": "brew pin set"}  # a pin set by hand, or Simon kept it at this release
    repo, tag = brew_repo(item["name"])
    rolling, unread = casks().get(item["name"], False), ""
    if rolling:
        notes, unread = notes_between(repo, item["old"], item["new"], tag) if repo else ("", "its repository")
    else:
        notes = release_notes(repo, item["new"], tag) if repo else ""
    out = {**item, "repo": repo, "notes": bool(notes)}
    use = used(item["name"], notes)
    if use:
        return {**out, "status": "held", "reason": f"the new release removes or changes {use}"}
    if unread:
        return {**out, "status": "deferred", "reason": f"release notes not readable ({unread}); tried again next night"}
    if not apply:
        return {**out, "status": "upgradable"}
    busy = {**out, "status": "deferred", "reason": "a live process runs from it; tried again next night"}
    if in_use(item["name"]):
        return busy
    # Baseline first: only a test green before the upgrade and red after it blames the upgrade (a test
    # already red on this host, e.g. a missing module, is not the new release's fault).
    green = [p for p in tests_for(item["name"]) if run_test(p)]
    if in_use(item["name"]):  # one can start during the baseline tests, which take minutes
        return busy
    if item["pinned"]:  # his `keep` was for the release before this one
        sh("brew", "unpin", kind(item["name"]), item["name"], timeout=120)
    failure = brew_upgrade(item["name"])
    if failure:
        return {**out, "status": "failed", "reason": failure}
    failed = [str(p.relative_to(CODE)) for p in green if not run_test(p)]
    if failed:
        return {**out, "status": "failed", "tests": failed, "reason": "tests fail after upgrade: " + ", ".join(failed)}
    return {**out, "status": "upgraded"}


def still_failing(brews: list) -> list:
    """Upgrades of earlier nights whose tests still fail: brew no longer calls them outdated, so nothing else names them."""
    rows = []
    for r in _last().get("brew", []):
        if r.get("tests") and r["name"] not in {b["name"] for b in brews}:
            failed = [t for t in r["tests"] if (CODE / t).is_file() and not run_test(CODE / t)]
            rows += [{**r, "tests": failed, "reason": "tests fail after upgrade: " + ", ".join(failed)}] if failed else []
    return rows


def run(apply: bool) -> dict:
    brews = [decide_and_apply(i, apply) for i in brew_outdated(BREWFILE)]
    brews += still_failing(brews) if apply else []
    skills = "not run"
    if apply:
        code, out = sh("bash", str(CODE / "bin" / "install-third-party-skills.sh"), timeout=1800)
        tail = out.strip().splitlines()[-1][:160] if out.strip() else f"exit {code}"
        skills = "ok" if code == 0 else "failed: " + tail
    result = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "apply": apply, "brew": brews,
              "skills": skills, "pinBumps": pins()}
    if apply:
        state_dir().mkdir(parents=True, exist_ok=True)
        (state_dir() / "last.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def _last() -> dict:
    try:
        return json.loads((state_dir() / "last.json").read_text())
    except (OSError, ValueError):
        return {}


def _kept() -> dict:
    try:
        return json.loads((state_dir() / "kept.json").read_text())
    except (OSError, ValueError):
        return {}


def keep(name: str) -> str:
    """Simon chose to stay: pin it, and leave out this release; the one after it goes in by itself again."""
    held = next((r for r in brew_outdated(BREWFILE) if r["name"] == name), None)
    if not held:
        return f"{name}: no newer release to stay behind"
    sh("brew", "pin", kind(name), name, timeout=120)
    kept = {**_kept(), name: held["new"]}
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "kept.json").write_text(json.dumps(kept, indent=2) + "\n")
    return f"{name}: kept at {held['old']}, pinned; the release after {held['new']} goes in by itself"


def upgrade(name: str) -> str:
    """Now, and also what was held: unpin, upgrade, run its tests."""
    if in_use(name):
        return f"{name}: not upgraded, a live process runs from it; end it first"
    sh("brew", "unpin", kind(name), name, timeout=120)
    green = [p for p in tests_for(name) if run_test(p)]
    if in_use(name):
        return f"{name}: not upgraded, a live process started during its tests; end it first"
    failure = brew_upgrade(name)
    if failure:
        return f"{name}: {failure}"
    failed = [str(p.relative_to(CODE)) for p in green if not run_test(p)]
    kept = _kept()
    kept.pop(name, None)
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "kept.json").write_text(json.dumps(kept, indent=2) + "\n")
    return f"{name}: upgraded" + (", tests FAIL: " + ", ".join(failed) if failed else ", tests pass")


def installed(name: str, version: str) -> bool:
    """True when Homebrew already holds this version: then an upgrade by hand did what the last night held back."""
    code, out = sh("brew", "--prefix", timeout=30)
    return code == 0 and any((Path(out.strip()) / shelf / name / version).is_dir() for shelf in ("Caskroom", "Cellar"))


def repairs(result: dict | None = None) -> list:
    """Each held or failed upgrade, one line: an agent's repair, never a question for Simon."""
    result = _last() if result is None else result
    kept = _kept()
    rows = [f"{r['name']} {r['old']} -> {r['new']}: {r['reason']}" for r in result.get("brew", [])
            if r.get("status") in ("held", "failed") and r.get("reason") != "brew pin set"
            and kept.get(r["name"]) != r["new"] and (r.get("tests") or not installed(r["name"], r["new"]))]
    return rows


def repair_line() -> str:
    """One SessionStart line while an upgrade needs a repair; '' when none does."""
    items = repairs()
    if not items:
        return ""
    return ("DEPS REPAIR: " + "; ".join(items[:4]) + ". For the agent that does the config work, never a question for Simon: change what the "
            "config uses or repair the failing test through /sk:agent-config-update, then python3 ~/.agents/bin/deps_update.py upgrade <name>")


def summary(result: dict) -> str:
    count = lambda s: sum(1 for r in result["brew"] if r.get("status") == s)
    went = ", ".join(f"{r['name']} {r['old']} -> {r['new']}" for r in result["brew"] if r.get("status") == "upgraded")
    return (f"{count('upgraded')} upgraded{f' ({went})' if went else ''}, {count('held')} held, {count('failed')} failed, "
            f"{count('deferred')} deferred, skills {result['skills']}, {len(result['pinBumps'])} pin bump(s) for the nightly agent")


def fetch_schedule() -> None:
    """Node's own support dates, for project_line(); a failed read keeps the last ones."""
    try:
        with urllib.request.urlopen(NODE_SCHEDULE, timeout=20) as answer:
            dates = json.load(answer)
        if dates.get("v24", {}).get("end"):
            state_dir().mkdir(parents=True, exist_ok=True)
            (state_dir() / "node-schedule.json").write_text(json.dumps(dates) + "\n")
    except (OSError, ValueError, AttributeError):
        pass


def project_node(folder: Path) -> tuple:
    """(major version, the file that says so) of a project; (0, '') when it names none."""
    for name in (".nvmrc", ".node-version"):
        try:
            found = re.match(r"v?(\d+)", (folder / name).read_text().strip())
        except (OSError, UnicodeDecodeError):
            continue
        if found:
            return int(found[1]), name
    return 0, ""


def project_line(folder: str, today: str = "") -> str:
    """One suggestion, once per project and Node line, when that line's support has ended or ends soon; else ''."""
    today = today or time.strftime("%Y-%m-%d")
    major, source = project_node(Path(folder))
    try:
        dates = json.loads((state_dir() / "node-schedule.json").read_text()) if major else {}
        end = dates[f"v{major}"]["end"]
        left = (time.mktime(time.strptime(end, "%Y-%m-%d")) - time.mktime(time.strptime(today, "%Y-%m-%d"))) / 86400
        best = max(int(v[1:]) for v, d in dates.items() if v[1:].isdigit() and d.get("lts", "9999") <= today < d["end"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    if left > SOON or best <= major:
        return ""
    code, common = sh("git", "-C", folder, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=10)
    key, told_file = f"{common.strip() if not code else folder} {major}", state_dir() / "node-told.json"
    try:
        told = json.loads(told_file.read_text())
    except (OSError, ValueError):
        told = {}
    if key in told:
        return ""
    told_file.write_text(json.dumps({**told, key: today}, indent=2) + "\n")
    return (f"NODE HINT: this project is on Node {major} ({source}), whose support {'ended' if left < 0 else 'ends'} {end}. Suggest it to Simon "
            f"once, in one line: Node {best}, supported to {dates[f'v{best}']['end']}. First read that its host and its packages take "
            f"that version, and say what would break. Change nothing in the project before his yes.")


def nightly() -> str:
    """The nightly entry: never raises (side work, references/code-best-practices.md § Background side work)."""
    fetch_schedule()
    try:
        result = run(apply=True)
        import orchestrator_log
        count = lambda *s: sum(1 for r in result["brew"] if r.get("status") in s and r.get("reason") != "brew pin set")
        orchestrator_log.signal("deps-nightly", upgraded=count("upgraded"), repairs=count("held", "failed"), deferred=count("deferred"))
        return summary(result)
    except Exception as exc:  # noqa: BLE001
        return f"failed: {type(exc).__name__}"


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else "check"
    if cmd == "check":
        print(json.dumps(run(apply=False), indent=2))
    elif cmd == "nightly":
        print(nightly())
    elif cmd == "repairs":
        print("\n".join(repairs()) or "none")
    elif cmd == "project-line":
        print(project_line(args[1] if len(args) > 1 else os.getcwd()))
    elif cmd in ("upgrade", "keep") and len(args) == 2:
        print(upgrade(args[1]) if cmd == "upgrade" else keep(args[1]))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
