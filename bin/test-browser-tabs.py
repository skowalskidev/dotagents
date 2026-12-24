#!/usr/bin/env python3
"""Label every test-browser tab Claude opens, and close the tabs no live walk still needs.

references/browser-debugging.md § Tab labels and stale tabs owns the rule; this is its engine.

Two failures it exists for: a walk label set once with `document.title = ...` was overwritten by the
app on its next render, so Simon saw a window titled only with the app name; and earlier walks' windows stayed
open beside the current one, so he could not tell which window to use.

Usage:
  test-browser-tabs.py open --url URL --task "PR 1272" [--persona "SENDER 0107"] [--size 402x750] [--front]
      The one way to open a walk window: its own signed-out context, phone size, the label kept across every page
      load, opened behind the window in use (--front only when Simon asked to see it now). Once it has loaded it
      closes this owner's earlier windows only, then names unresolved stale windows without blocking the walk.
  test-browser-tabs.py step --task TASK [--owner NAME] [--port 9222]
      Print this step's walk labels and any leftover windows; never block the reply.
  test-browser-tabs.py label --task "PR 1272" [--persona "SENDER 0107"] [--owner NAME] [--out FILE]
      Print the label-keeper JavaScript. Pass it as `initScript` to every chrome-devtools
      `navigate_page`, and run it once with `evaluate_script` (format "script", or `sourcePath` of
      --out) right after `new_page`. It keeps the tab title at
        ▶ <task> · <persona> · <page title> · @<owner>
      whatever the page later writes to <title>. Idempotent: re-running it re-labels in place.
  test-browser-tabs.py list  [--port 9222] [--owner NAME] [--task "PR 1272"] [--json]
  test-browser-tabs.py sweep [--port 9222] [--owner NAME] [--task "PR 1272"] [--dry-run]
      Classify every page of the test browser, and (sweep) close each stale one.
  test-browser-tabs.py used  [--port 9222]      (bin/test-browser.sh: who launched or reused this browser)
  test-browser-tabs.py ended [--port N] [--dry-run]     the unattended pass, below

Classes (one per page):
  own     labelled with this owner (and this --task, when given)       kept
  live    labelled by another owner whose session is live and whose
          walk was driven in the last IDLE_MIN minutes                  kept
  unknown labelled by another owner, but the session probe failed       kept
  stale   blank (about:blank, new-tab page), unlabelled, labelled by an
          owner with no live session, idle past IDLE_MIN, or an own tab
          of a different --task                                         closed by sweep

`ended` is the unattended pass bin/session-reaper.py's tick runs. No session asked, so only an owner proven ended
counts (no live, parked or quota-waiting session in that folder, and its last walk over HOLD_H old): its tabs close.
An unlabelled tab, a label with no walk record and a browser with no launch record are listed and never touched.
A browser whose launcher ended is stopped once only blank tabs are left in it.

The owner is the session's workspace folder name (git top level of the cwd), e.g. the
worktree "fix-login". A session is live when a running Claude/Codex process has its cwd in a folder
of that name (bin/port-registry.sh sessions, the shared detector). Every `label` and `sweep` call,
and hooks/test-browser-label-guard.py on every labelled `navigate_page`, touches the owner's
heartbeat file under HEARTBEAT_DIR.

Exit codes: 0 ok · 2 usage · 3 no browser answers on the port
            · 5 the port is not Chrome for Testing (nothing is listed or closed)
Python 3.9+, standard library only.
"""
import argparse
import json
import os
import re
import selectors
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ended_sessions
import node_playwright

MARK = "▶ "                      # ▶, the label's first characters
SEP = " · "                      # " · "
GLOBAL = "__claudeTabLabel"           # the page global the keeper installs; the guard hook keys on it
IDLE_MIN = 30                         # minutes without a heartbeat before a live owner's tab is stale
HOLD_H = ended_sessions.PREVIEW_H     # an ended owner's tab may be a preview Simon hasn't answered yet
LAUNCHER = Path(__file__).resolve().parent / "test-browser.sh"
BLANK = ("about:blank", "chrome://newtab/", "chrome://new-tab-page/", "")
HOME = Path(os.environ.get("HOME", str(Path.home())))
CHECKPOINTS = HOME / ".agents" / "state" / "quota" / "checkpoints"
HEARTBEAT_DIR = Path(os.environ.get("AGENT_TEST_BROWSER_WALKS_DIR", str(HOME / ".agents" / "test-browser-walks")))
PORT_REGISTRY = Path(__file__).resolve().parent / "port-registry.sh"
WINDOW = Path(__file__).resolve().parent / "test-browser-window.mjs"
OWNER_RE = re.compile(r"[^A-Za-z0-9._-]+")
LABEL_RE = re.compile(r"^" + re.escape(MARK) + r"(?P<body>.*)" + re.escape(SEP) + r"@(?P<owner>[A-Za-z0-9._-]+)$")

KEEPER = r"""(() => {
  const L = %(label)s;
  const w = window;
  if (w.%(glob)s) { w.%(glob)s.set(L); return; }
  let cur = L;
  const base = (t) => {
    t = t || "";
    if (t === cur.head + cur.suffix) return "";
    if (t.startsWith(cur.prefix)) t = t.slice(cur.prefix.length);
    if (t.endsWith(cur.suffix)) t = t.slice(0, t.length - cur.suffix.length);
    return t;
  };
  const make = (b) => (b ? cur.prefix + b : cur.head) + cur.suffix;
  const want = (t) => make(base(t));
  const apply = () => { const t = document.title; const n = want(t); if (t !== n) document.title = n; };
  let watching = null;
  const obs = new MutationObserver(() => { if (document.head && watching !== document.head) watch(); apply(); });
  const watch = () => {
    obs.disconnect();
    watching = document.head || null;
    obs.observe(watching || document, { childList: true, subtree: true, characterData: true });
  };
  w.%(glob)s = {
    set(next) { const b = base(document.title); cur = next; w.%(glob)s.label = next; document.title = make(b); },
    label: L,
  };
  watch();
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => { watch(); apply(); });
  apply();
})();"""


def owner_of(cwd: str) -> str:
    try:
        top = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        top = ""
    return OWNER_RE.sub("-", Path(top or cwd).name).strip("-") or "session"


def label_parts(task: str, persona: str, owner: str) -> dict:
    head = SEP.join(p for p in (task.strip(), persona.strip()) if p)
    return {"head": MARK + head, "prefix": MARK + head + SEP, "suffix": SEP + "@" + owner, "task": task.strip(),
            "persona": persona.strip(), "owner": owner}


def keeper_js(parts: dict) -> str:
    return KEEPER % {"label": json.dumps(parts, ensure_ascii=False), "glob": GLOBAL}


def touch(owner: str, task: str = "") -> None:
    """Record that this owner drove its walk now. Best effort: a heartbeat never blocks a walk."""
    try:
        HEARTBEAT_DIR.mkdir(parents=True, exist_ok=True)
        (HEARTBEAT_DIR / owner).write_text(json.dumps({"task": task, "at": int(time.time())}) + "\n")
    except OSError:
        pass


def heartbeat_age_min(owner: str):
    try:
        return (time.time() - (HEARTBEAT_DIR / owner).stat().st_mtime) / 60
    except OSError:
        return None


def live_owners():
    """Folder names holding a live Claude/Codex session, or None when the probe fails."""
    fixture = os.environ.get("AGENT_TEST_BROWSER_TABS_SESSIONS")
    if fixture == "!fail":                                              # test suite only
        return None
    if fixture is not None:
        cwds = [c for c in fixture.split("\n") if c]
    else:
        try:
            res = subprocess.run(["bash", str(PORT_REGISTRY), "sessions"], capture_output=True, text=True,
                                 timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if res.returncode:
            return None
        cwds = [c for c in res.stdout.splitlines() if c]
    names = set()
    for cwd in cwds:
        names.update(OWNER_RE.sub("-", part) for part in Path(cwd).parts)
    return names


def ps_field(pid: int, field: str) -> str:
    try:
        return subprocess.run(["ps", "-p", str(pid), "-o", field + "="], capture_output=True, text=True, timeout=5,
                              env={**os.environ, "LC_ALL": "C"}).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def test_browsers(only: int = 0) -> dict:
    """{port: pid} of every Chrome for Testing listening here (ONLY: just that port); None when the listeners can't
    be read."""
    listeners = ended_sessions.listening()
    if listeners is None:
        return None
    return {int(port): pid for pid, ports in listeners.items()
            if (not only or str(only) in ports) and "Google Chrome for Testing" in ps_field(pid, "comm")
            for port in ports if port.isdigit()}


def is_test_browser(port: int) -> bool:
    if os.environ.get("AGENT_TEST_BROWSER_TABS_ANY_BROWSER") == "1":   # test suite only
        return True
    return port in (test_browsers(port) or {})


def receipt_path(port: int) -> Path:
    return HEARTBEAT_DIR / f"browser-{port}.receipt"


def record_use(port: int, owner: str) -> None:
    """Who launched or last reused this browser: the one proof of ownership a browser with only blank tabs has."""
    pid = (test_browsers() or {}).get(port)
    if pid is None:
        return
    try:
        HEARTBEAT_DIR.mkdir(parents=True, exist_ok=True)
        receipt_path(port).write_text(json.dumps({"owner": owner, "at": int(time.time()), "pid": pid,
                                                  "started": ps_field(pid, "lstart")}) + "\n")
    except OSError:
        pass


def parked_owners():
    """Folder names of sessions stopped on purpose that will resume (parked, or waiting for a quota reset), or
    None when a record can't be read."""
    try:
        import session_park
        cwds = [row.get("cwd") for row in session_park.parked_rows().values()]
        for f in CHECKPOINTS.glob("*.json"):
            row = json.loads(f.read_text())
            if row.get("status") == "pending":
                cwds.append(row.get("cwd"))
    except (OSError, ValueError, AttributeError, ImportError):
        return None
    return {OWNER_RE.sub("-", part) for cwd in cwds if cwd for part in Path(str(cwd)).parts}


def stop_browser(port: int) -> bool:
    try:
        return subprocess.run(["bash", str(LAUNCHER), "stop", "--port", str(port)], capture_output=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ended_pass(port: int, dry: bool = False) -> dict:
    """One browser, unattended: {closed, unclear, kept, stopped}, or {skipped} when nothing can be proven."""
    if not is_test_browser(port):
        return {"skipped": "not Chrome for Testing"}
    try:
        found = pages(port)
    except (urllib.error.URLError, OSError, ValueError):
        return {"skipped": "browser could not be read"}
    live, parked = live_owners(), parked_owners()
    if live is None or parked is None:
        return {"skipped": "session probe failed"}
    live |= parked
    out, needed = {"closed": [], "unclear": [], "kept": 0, "stopped": False}, False

    def unclear(item, why):
        out["unclear"].append({"item": item, "owner": "unknown", "why": why})

    for page in found:
        url, title = page.get("url", ""), page.get("title", "")
        if url in BLANK:
            continue
        shown = f"{title or '(no title)'} {url.split('?')[0].split('#')[0]} (port {port})"
        label = LABEL_RE.match(title)
        age = heartbeat_age_min(label.group("owner")) if label else None
        if not label:
            needed = True
            unclear("tab " + shown, "unlabelled, so nothing says whose it is")
        elif label.group("owner") in live or age is not None and age < HOLD_H * 60:
            needed = True
            out["kept"] += 1
        elif age is None:
            needed = True
            unclear("tab " + shown, "no walk record says when its owner last used it")
        elif dry or close(port, page.get("id", "")):
            out["closed"].append(shown)
        else:
            needed = True
            unclear("tab " + shown, "its owner ended and the close failed")
    if needed:
        return out
    pid = (test_browsers() or {}).get(port)
    try:
        receipt = json.loads(receipt_path(port).read_text())
    except (OSError, ValueError):
        receipt = {}
    if pid is None or receipt.get("pid") != pid or receipt.get("started") != ps_field(pid, "lstart"):
        unclear(f"test browser on port {port}", "no launch record for this process and no live walk in it")
    elif receipt.get("owner") not in live and time.time() - float(receipt.get("at") or 0) >= HOLD_H * 3600:
        out["stopped"] = dry or stop_browser(port)
        if not out["stopped"]:
            unclear(f"test browser on port {port}", "its launcher ended and the stop failed")
        elif not dry:
            receipt_path(port).unlink(missing_ok=True)
    return out


def pages(port: int):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as res:
        return [p for p in json.load(res) if p.get("type") == "page"]


def classify(page: dict, owner: str, task: str, live) -> tuple:
    url, title = page.get("url", ""), page.get("title", "")
    if url in BLANK:
        return "stale", "blank tab"
    m = LABEL_RE.match(title)
    if not m:
        return "stale", "unlabelled, so no live walk owns it"
    tab_owner = m.group("owner")
    if tab_owner == owner:
        if task and not m.group("body").startswith(task + SEP) and m.group("body") != task:
            return "stale", "own tab of an earlier task"
        return "own", "this session"
    if live is None:
        return "unknown", f"owner @{tab_owner}: session probe failed, kept"
    if tab_owner not in live:
        return "stale", f"owner @{tab_owner} has no live session"
    age = heartbeat_age_min(tab_owner)
    if age is not None and age > IDLE_MIN:
        return "stale", f"owner @{tab_owner} idle {int(age)} min (over {IDLE_MIN})"
    return "live", f"owner @{tab_owner} is live"


def close(port: int, target: str) -> bool:
    for method in ("GET", "PUT"):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/json/close/{target}", method=method)
            with urllib.request.urlopen(req, timeout=5) as res:
                if res.status == 200:
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code != 405:
                return False
        except (urllib.error.URLError, OSError):
            return False
    return False


def leftover_notice(found, owner, task, live):
    """Name unresolved stale windows without granting permission to close an unknown/foreign owner."""
    return [p.get("title") or ("unlabelled window " + str(p.get("id", "?"))) for p in found
            if classify(p, owner, task, live)[0] == "stale"]


def open_window(args) -> int:
    owner = OWNER_RE.sub("-", args.owner).strip("-") if args.owner else owner_of(os.getcwd())
    size = re.fullmatch(r"([1-9]\d*)x([1-9]\d*)", args.size)
    if not owner or not args.task.strip() or not (size or args.size == "full"):
        print("test-browser-tabs: name the owner/task and use WIDTHxHEIGHT or full", file=sys.stderr)
        return 2
    parts = label_parts(args.task, args.persona, owner)
    spec = {"port": args.port, "url": args.url, "js": keeper_js(parts), "front": args.front,
            "width": int(size[1]) if size else 0, "height": int(size[2]) if size else 0}
    try:
        pages(args.port)
    except (urllib.error.URLError, OSError, ValueError):
        print(f"test-browser-tabs: no browser answers on 127.0.0.1:{args.port}", file=sys.stderr)
        return 3
    if not is_test_browser(args.port):
        print("test-browser-tabs: this port is not Chrome for Testing; nothing opened", file=sys.stderr)
        return 5
    found_sdk, groups = node_playwright.find()
    if not found_sdk:
        print(node_playwright.not_found_message(groups), file=sys.stderr)
        return 1
    spec["playwright"] = found_sdk[0]
    keeper = subprocess.Popen(["node", str(WINDOW), json.dumps(spec)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(keeper.stdout, selectors.EVENT_READ)
            if not ready.select(timeout=45):
                raise ValueError("window startup timed out")
            new = json.loads(os.read(keeper.stdout.fileno(), 65536) or b"{}")
        if not new.get("id"):
            raise ValueError(new.get("error", "window startup failed; the existing browser runtime is required"))
    except (ValueError, OSError) as error:
        if keeper.poll() is None:
            keeper.kill()
        keeper.wait(timeout=5)
        print(f"test-browser-tabs: {error}", file=sys.stderr)
        return 1
    finally:
        keeper.stdout.close()
    touch(owner, args.task.strip())
    live = live_owners()
    found = pages(args.port)
    failed = []
    for page in found:
        title, target = page.get("title", ""), page.get("id")
        if target == new["id"]:
            print(f"Walk window: {title}\nid {target}")
            continue
        label = LABEL_RE.match(title)
        ours = bool(label and label.group("owner") == owner)
        earlier = title.endswith(parts["suffix"]) and (title[:-len(parts["suffix"])] + SEP).startswith(parts["head"] + SEP)
        if ours and (earlier or classify(page, owner, args.task.strip(), live)[0] == "stale"):
            if not close(args.port, target):
                failed.append(title + " (" + str(target) + ")")
    for title in dict.fromkeys(failed + leftover_notice(pages(args.port), owner, args.task.strip(), live)):
        print("Leftover window: " + title)
    return 0


def walk_step(args) -> int:
    """Print the window labels for this step and name leftovers; no reply gate or matcher."""
    owner = args.owner or owner_of(os.getcwd())
    try:
        found = pages(args.port)
    except (urllib.error.URLError, OSError, ValueError):
        print("Window notice unavailable: browser could not be read")
        return 0
    if not is_test_browser(args.port):
        print("Window notice unavailable: this is not Chrome for Testing")
        return 0
    touch(owner, args.task)
    live = live_owners()
    for page in found:
        if classify(page, owner, args.task, live)[0] == "own":
            print("Walk window: " + page.get("title", ""))
    for title in leftover_notice(found, owner, args.task, live):
        print("Leftover window: " + title)
    return 0


def survey(args) -> int:
    owner = args.owner or owner_of(os.getcwd())
    try:
        found = pages(args.port)
    except (urllib.error.URLError, OSError, ValueError):
        print(f"test-browser-tabs: no browser answers on 127.0.0.1:{args.port}", file=sys.stderr)
        return 3
    if not is_test_browser(args.port):
        print(f"test-browser-tabs: port {args.port} is not Chrome for Testing; nothing listed or closed",
              file=sys.stderr)
        return 5
    touch(owner, args.task)
    live = live_owners()
    rows = []
    for page in found:
        verdict, reason = classify(page, owner, args.task, live)
        row = {"id": page.get("id"), "class": verdict, "reason": reason, "title": page.get("title", ""),
               "url": page.get("url", "")}
        if args.action == "sweep" and verdict == "stale" and not args.dry_run:
            row["closed"] = close(args.port, page.get("id", ""))
        rows.append(row)
    if getattr(args, "json", False):
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            done = {True: " -> closed", False: " -> CLOSE FAILED"}.get(row.get("closed"), "")
            print(f"{row['class']:<7} {row['title'][:70]!r} {row['url'][:60]} ({row['reason']}){done}")
        kept = sum(r["class"] != "stale" for r in rows)
        stale = sum(r["class"] == "stale" for r in rows)
        verb = "closed" if args.action == "sweep" and not args.dry_run else "stale"
        print(f"owner @{owner}: {kept} kept, {stale} {verb}")
    return 1 if any(r.get("closed") is False for r in rows) else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    lab = sub.add_parser("label", help="print the label-keeper JavaScript")
    lab.add_argument("--task", required=True, help='the PR or ticket the tab serves, e.g. "PR 1272"')
    lab.add_argument("--persona", default="", help='who the tab is, e.g. "SENDER 0107"; omit for one-persona walks')
    lab.add_argument("--owner", default="", help="the session's workspace folder name (default: from the cwd)")
    lab.add_argument("--out", default="", help="also write the script here, for evaluate_script sourcePath")
    new = sub.add_parser("open", help="open one labelled phone-size window and close the previous one")
    new.add_argument("--url", required=True)
    new.add_argument("--task", required=True)
    new.add_argument("--persona", default="")
    new.add_argument("--owner", default="")
    new.add_argument("--port", type=int, default=9222)
    new.add_argument("--size", default="402x750", help='WIDTHxHEIGHT, or "full" for a desktop page')
    new.add_argument("--front", action="store_true", help="bring it to the front: only when Simon asked to see it now")
    for name in ("list", "sweep", "step"):
        p = sub.add_parser(name)
        p.add_argument("--port", type=int, default=9222)
        p.add_argument("--owner", default="")
        p.add_argument("--task", default="", help="close own tabs labelled with any other task")
        if name == "list":
            p.add_argument("--json", action="store_true")
        else:
            p.add_argument("--dry-run", action="store_true")
    used = sub.add_parser("used")
    used.add_argument("--port", type=int, default=9222)
    used.add_argument("--owner", default="")
    done = sub.add_parser("ended")
    done.add_argument("--port", type=int, default=0, help="one browser; default every Chrome for Testing")
    done.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "used":
        record_use(args.port, OWNER_RE.sub("-", args.owner).strip("-") or owner_of(os.getcwd()))
        return 0
    if args.action == "ended":
        ports = [args.port] if args.port else sorted(test_browsers() or {})
        print(json.dumps({str(p): ended_pass(p, args.dry_run) for p in ports}, ensure_ascii=False, indent=2))
        return 0
    if args.action == "label":
        if not args.task.strip():
            parser.error("--task must name the PR or ticket")
        owner = OWNER_RE.sub("-", args.owner).strip("-") if args.owner else owner_of(os.getcwd())
        js = keeper_js(label_parts(args.task, args.persona, owner))
        if args.out:
            Path(args.out).write_text(js + "\n")
        touch(owner, args.task.strip())
        print(js)
        return 0
    if args.action == "open":
        return open_window(args)
    if args.action == "step":
        return walk_step(args)
    return survey(args)


if __name__ == "__main__":
    sys.exit(main())
