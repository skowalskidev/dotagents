#!/usr/bin/env python3
"""Pins bin/test-browser-tabs.py: the label survives the page rewriting its own title, and sweep
closes exactly the stale tabs (blank, unlabelled, ended or idle owner, own earlier task) while every
live walk's tab stays open. The label check runs in real Chromium through Node Playwright."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = HERE / "test-browser-tabs.py"
sys.path.insert(0, str(HERE))
import node_playwright  # noqa: E402

FAILURES: list[str] = []


def check(ok: bool, msg: str) -> None:
    if not ok:
        FAILURES.append(msg)


def run(args, env=None, cwd=None):
    full = dict(os.environ, **(env or {}))
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True,
                          timeout=60, env=full, cwd=cwd)


# ---------------------------------------------------------------- the label in a real browser

BROWSER_JS = r"""
const { chromium } = require(process.env.PW);
const keeper = process.env.KEEPER, relabel = process.env.RELABEL;
const html = "<!doctype html><html><head><title>Flight Search</title></head><body></body></html>";
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage();
  await page.route("http://walk.test/**", r => r.fulfill({ contentType: "text/html", body: html }));
  await page.addInitScript(keeper);
  const seen = [];
  const step = async (js) => { if (js) await page.evaluate(js); seen.push(await page.title()); };
  await page.goto("http://walk.test/");
  await step("");
  await step('document.title = "Example App"');
  await step('history.pushState({}, "", "/next"); document.title = "Checkout"');
  await step('const t = document.createElement("title"); t.textContent = "Swapped"; document.querySelector("title").replaceWith(t)');
  await step('document.title = ""');
  await page.reload(); await step("");
  await step(relabel);
  await step(keeper);
  await browser.close();
  console.log(JSON.stringify(seen));
})().catch(e => { console.error(e); process.exit(1); });
"""


def check_label_survives_the_page() -> None:
    found, groups = node_playwright.find()
    if not found:
        FAILURES.append(node_playwright.not_found_message(groups))
        return
    keeper = run(["label", "--task", "PR 1272", "--persona", "SENDER 0107", "--owner", "auckland"],
                 env={"AGENT_TEST_BROWSER_WALKS_DIR": tempfile.mkdtemp()}).stdout
    relabel = run(["label", "--task", "PR 1272", "--persona", "FRIEND 0108", "--owner", "auckland"],
                  env={"AGENT_TEST_BROWSER_WALKS_DIR": tempfile.mkdtemp()}).stdout
    res = subprocess.run(["node", "-e", BROWSER_JS], capture_output=True, text=True, timeout=120,
                         env=dict(os.environ, PW=found[0], KEEPER=keeper, RELABEL=relabel))
    if res.returncode:
        FAILURES.append("browser label run failed: " + res.stderr[-800:])
        return
    seen = json.loads(res.stdout.strip().splitlines()[-1])
    s, f = "▶ PR 1272 · SENDER 0107", "▶ PR 1272 · FRIEND 0108"
    tail = " · @auckland"
    want = [s + " · Flight Search" + tail,   # first paint
            s + " · Example App" + tail,             # the app rewrote document.title
            s + " · Checkout" + tail,              # client-side navigation + new title
            s + " · Swapped" + tail,               # the <title> element replaced
            s + tail,                                   # the app cleared the title
            s + " · Flight Search" + tail,   # full reload: the init script re-ran
            f + " · Flight Search" + tail,   # re-labelled in place, no double prefix
            s + " · Flight Search" + tail]   # the same keeper again is idempotent
    check(seen == want, "label did not hold:\n  got  %r\n  want %r" % (seen, want))


# ---------------------------------------------------------------- classify and sweep

class FakeBrowser:
    def __init__(self, pages):
        self.pages = list(pages)
        self.closed: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/json/list":
                    body = json.dumps(owner.pages).encode()
                elif self.path.startswith("/json/close/"):
                    target = self.path.rsplit("/", 1)[1]
                    owner.closed.append(target)
                    owner.pages = [p for p in owner.pages if p["id"] != target]
                    body = b"Target is closing"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()


def label(task, persona, title, owner):
    head = " · ".join(x for x in (task, persona) if x)
    return "▶ " + head + (" · " + title if title else "") + " · @" + owner


PAGES = [
    {"id": "blank", "type": "page", "url": "about:blank", "title": "about:blank"},
    {"id": "unlabelled", "type": "page", "url": "http://100.64.0.1:10002/app", "title": "Flight Search"},
    {"id": "own", "type": "page", "url": "http://127.0.0.1:3010/app", "title": label("PR 1272", "SENDER 0107", "Invite", "auckland")},
    {"id": "own-old", "type": "page", "url": "http://127.0.0.1:3010/app", "title": label("PR 1270", "", "Checkout", "auckland")},
    {"id": "live", "type": "page", "url": "http://127.0.0.1:3020/app", "title": label("ABC-1662", "", "Settings", "tokyo")},
    {"id": "idle", "type": "page", "url": "http://127.0.0.1:3030/app", "title": label("PR 1201", "", "Home", "daegu")},
    {"id": "ended", "type": "page", "url": "http://127.0.0.1:3040/app", "title": label("PR 1199", "", "Home", "lusaka")},
    {"id": "worker", "type": "service_worker", "url": "chrome-extension://x/bg.js", "title": "Service Worker"},
]


def check_sweep_closes_only_stale_tabs() -> None:
    walks = Path(tempfile.mkdtemp())
    for owner in ("tokyo", "daegu"):
        (walks / owner).write_text("{}\n")
    old = time.time() - 45 * 60
    os.utime(walks / "daegu", (old, old))
    env = {"AGENT_TEST_BROWSER_WALKS_DIR": str(walks), "AGENT_TEST_BROWSER_TABS_ANY_BROWSER": "1",
           "AGENT_TEST_BROWSER_TABS_SESSIONS": "/w/project/auckland\n/w/project/tokyo\n/w/project/daegu"}
    fake = FakeBrowser(PAGES)
    try:
        base = ["--port", str(fake.port), "--owner", "auckland", "--task", "PR 1272"]
        listed = run(["list", *base, "--json"], env=env)
        rows = {r["id"]: r["class"] for r in json.loads(listed.stdout)}
        want = {"blank": "stale", "unlabelled": "stale", "own": "own", "own-old": "stale",
                "live": "live", "idle": "stale", "ended": "stale"}
        check(rows == want, f"list classes: got {rows}, want {want}")
        check(fake.closed == [], "list must never close a tab")
        dry = run(["sweep", *base, "--dry-run"], env=env)
        check(dry.returncode == 0 and fake.closed == [], "sweep --dry-run closed a tab")
        swept = run(["sweep", *base], env=env)
        check(swept.returncode == 0, "sweep failed: " + swept.stderr)
        check(sorted(fake.closed) == sorted(k for k, v in want.items() if v == "stale"),
              f"sweep closed {sorted(fake.closed)}")
        check((walks / "auckland").is_file(), "sweep must record this owner's heartbeat")
        # Without --task, every own tab is kept.
        fake.pages = list(PAGES)
        fake.closed = []
        rows = {r["id"]: r["class"] for r in json.loads(
            run(["list", "--port", str(fake.port), "--owner", "auckland", "--json"], env=env).stdout)}
        check(rows["own-old"] == "own", "own tab of another task must be kept when no --task is given")
        # A failed session probe keeps every other owner's tab.
        rows = {r["id"]: r["class"] for r in json.loads(run(
            ["list", *base, "--json"], env=dict(env, AGENT_TEST_BROWSER_TABS_SESSIONS="!fail")).stdout)}
        check(rows["live"] == rows["idle"] == rows["ended"] == "unknown",
              f"failed probe must keep other owners' tabs: {rows}")
        # A port that is not Chrome for Testing is refused before anything closes.
        strict = {k: v for k, v in env.items() if k != "AGENT_TEST_BROWSER_TABS_ANY_BROWSER"}
        refused = run(["sweep", *base], env=strict)
        check(refused.returncode == 5 and fake.closed == [],
              f"non-test browser: exit {refused.returncode}, closed {fake.closed}")
    finally:
        fake.stop()
    nothing = run(["list", "--port", "1", "--owner", "auckland"], env=env)
    check(nothing.returncode == 3, f"no browser on the port must exit 3, got {nothing.returncode}")


def check_ended_pass() -> None:
    """The unattended pass: only an owner proven ended loses a tab or its browser; unknown owners are listed."""
    import importlib.util
    from unittest.mock import patch
    spec = importlib.util.spec_from_file_location("walk_tabs_ended", TOOL)
    tabs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tabs)
    tmp = Path(tempfile.mkdtemp())
    (tmp / "checkpoints").mkdir()
    (tmp / "checkpoints" / "a.json").write_text(json.dumps({"status": "pending", "cwd": "/w/project/quota"}))
    (tmp / "checkpoints" / "b.json").write_text(json.dumps({"status": "resumed", "cwd": "/w/project/lusaka"}))
    walks = tmp / "walks"
    walks.mkdir()
    for owner, hours in (("recent", 47), ("lusaka", 49)):
        (walks / owner).write_text("{}\n")
        old = time.time() - hours * 3600
        os.utime(walks / owner, (old, old))

    def page(name, owner, url="http://127.0.0.1:3000/app?token=secret"):
        return {"id": name, "type": "page", "url": url, "title": label("PR 1", "", "Home", owner)}

    ended = [page("ended", "lusaka"), {"id": "blank", "type": "page", "url": "about:blank", "title": ""}]
    mixed = ended + [page("live", "tokyo"), page("parked", "parked"), page("quota", "quota"), page("recent", "recent"),
                     page("norecord", "oslo"),
                     {"id": "plain", "type": "page", "url": "http://x.test/y?k=1", "title": "Flight Search"}]
    import session_park
    env = {"AGENT_TEST_BROWSER_TABS_SESSIONS": "/w/project/tokyo"}
    closed, stopped = [], []
    state = {"pages": mixed, "pid": 41, "started": "s1", "probe": None}
    with patch.dict(os.environ, env), patch.object(tabs, "HEARTBEAT_DIR", walks), \
         patch.object(tabs, "CHECKPOINTS", tmp / "checkpoints"), \
         patch.object(session_park, "parked_rows", return_value={"t1": {"cwd": "/w/project/parked"}}), \
         patch.object(tabs, "is_test_browser", return_value=True), \
         patch.object(tabs, "pages", side_effect=lambda port: state["pages"]), \
         patch.object(tabs, "close", side_effect=lambda port, target: closed.append(target) or True), \
         patch.object(tabs, "test_browsers", side_effect=lambda: {9222: state["pid"]}), \
         patch.object(tabs, "ps_field", side_effect=lambda pid, field: state["started"]), \
         patch.object(tabs, "stop_browser", side_effect=lambda port: stopped.append(port) or True):
        out = tabs.ended_pass(9222)
        check(closed == ["ended"], f"only the ended owner's tab closes: {closed}")
        check(out["kept"] == 4 and not stopped, f"live, parked, quota-waiting and recent tabs stay: {out}")
        items = [row["item"] for row in out["unclear"]]
        check(len(items) == 2 and "oslo" in items[0] and "Flight Search" in items[1] and "k=1" not in items[1],
              f"a tab with no walk record and an unlabelled one are listed without their query, never closed: {items}")
        state["pages"] = ended
        tabs.receipt_path(9222).unlink(missing_ok=True)
        closed.clear()
        out = tabs.ended_pass(9222)
        check(not stopped and [row["owner"] for row in out["unclear"]] == ["unknown"],
              f"no launch record: listed, not stopped: {out}")

        def receipt(owner="lusaka", hours=49, pid=41, started="s1"):
            tabs.receipt_path(9222).write_text(json.dumps(
                {"owner": owner, "at": time.time() - hours * 3600, "pid": pid, "started": started}))
            return tabs.ended_pass(9222)

        check(receipt(owner="tokyo")["stopped"] is False and not stopped, "a live launcher keeps its browser")
        check(receipt(hours=47)["stopped"] is False and not stopped, "a young launch waits")
        check(receipt(pid=40)["unclear"] and not stopped, "another process on the port is not the recorded one")
        check(receipt(started="s0")["unclear"] and not stopped, "a reused pid is not the recorded one")
        tabs.receipt_path(9222).write_text(json.dumps({"owner": "lusaka", "at": 0, "pid": 41, "started": "s1"}))
        closed.clear()
        dry = tabs.ended_pass(9222, dry=True)
        check(dry["stopped"] is True and not stopped and not closed, f"a preview closes and stops nothing: {dry}")
        check(receipt()["stopped"] is True and stopped == [9222] and not tabs.receipt_path(9222).exists(),
              "an ended launcher's blank browser stops")
        state["pages"] = mixed
        closed.clear()
        with patch.dict(os.environ, {"AGENT_TEST_BROWSER_TABS_SESSIONS": "!fail"}):
            out = tabs.ended_pass(9222)
        check("skipped" in out and not closed, "a failed session probe closes nothing")


def check_launcher_records_use() -> None:
    tmp = Path(tempfile.mkdtemp())
    shims = tmp / "shim"
    shims.mkdir()
    for name, body in (("curl", "exit 0"),
                       ("lsof", 'case "$*" in *-t*) echo 123 ;; *) printf "p123\\nn127.0.0.1:9222\\n" ;; esac'),
                       ("ps", 'case "$*" in *lstart*) echo "Thu Dec 24 10:00:00 2026" ;; '
                              '*) echo "/x/Google Chrome for Testing --headless" ;; esac')):
        (shims / name).write_text("#!/bin/sh\n" + body + "\n")
        (shims / name).chmod(0o755)
    where = tmp / "tokyo"
    where.mkdir()
    res = subprocess.run(["bash", str(HERE / "test-browser.sh"), "launch"], capture_output=True, text=True, timeout=60,
                         cwd=where, env=dict(os.environ, PATH=f"{shims}{os.pathsep}{os.environ['PATH']}",
                                             AGENT_TEST_BROWSER_WALKS_DIR=str(tmp / "walks")))
    record = tmp / "walks" / "browser-9222.receipt"
    got = json.loads(record.read_text()) if record.is_file() else {}
    check(res.returncode == 0 and got.get("owner") == "tokyo" and got.get("pid") == 123,
          f"launch or reuse records its session: {res.returncode} {res.stderr} {got}")


def check_label_cli() -> None:
    walks = tempfile.mkdtemp()
    res = run(["label", "--task", "  "], env={"AGENT_TEST_BROWSER_WALKS_DIR": walks})
    check(res.returncode == 2, "an empty --task must be a usage error")
    out = Path(walks) / "keeper.js"
    res = run(["label", "--task", "PR 9", "--owner", "my space", "--out", str(out)],
              env={"AGENT_TEST_BROWSER_WALKS_DIR": walks})
    check(res.returncode == 0 and out.read_text().strip() == res.stdout.strip(),
          "--out must write the same script it prints")
    check("@my-space" in res.stdout and "__claudeTabLabel" in res.stdout,
          "owner names are slugged and the keeper carries the guard's marker")
    check((Path(walks) / "my-space").is_file(), "label must record the owner's heartbeat")


class Site(BaseHTTPRequestHandler):
    """/one sets a cookie and moves to /two by itself; each page's title holds its name, its width and its cookie."""
    def do_GET(self):
        move = "setTimeout(() => location.href = '/two', 300)" if self.path == "/one" else ""
        title = "document.title = '%s ' + innerWidth + ' [' + '%s' + ']'" % (self.path, self.headers.get("Cookie", ""))
        body = f"<!doctype html><meta name=viewport content='width=device-width'><title>x</title><script>{title};{move}</script>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        if self.path == "/one":
            self.send_header("Set-Cookie", "who=me")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *_):
        pass


def check_open_gives_one_labelled_window_per_persona() -> None:
    found, _ = node_playwright.find()
    if not found:
        return  # check_label_survives_the_page already reports it
    chrome = subprocess.run(["node", "-p", "require(process.env.PW).chromium.executablePath()"], capture_output=True,
                            text=True, env=dict(os.environ, PW=found[0])).stdout.strip()
    site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    here = f"http://127.0.0.1:{site.server_port}"
    # novm: `python3` starts this test, not the Mac's own; the closing browser still writes in the folder
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        browser = subprocess.Popen([chrome, "--headless=new", "--remote-debugging-port=0", "--no-first-run",
                                    # Playwright's own launch() default; Ubuntu refuses the sandbox to an unpacked browser. Only /one and /two open here.
                                    *(["--no-sandbox"] if sys.platform.startswith("linux") else []),
                                    f"--user-data-dir={tmp}/p"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            ready = Path(tmp) / "p" / "DevToolsActivePort"
            for _ in range(150):
                if ready.exists() and ready.read_text().strip():
                    break
                time.sleep(0.1)
            if not ready.exists():
                check(False, f"the test's own browser never started: {chrome} (exit {browser.poll()})")
                return
            port = ready.read_text().split()[0]
            env = {"AGENT_TEST_BROWSER_WALKS_DIR": tmp, "AGENT_TEST_BROWSER_TABS_ANY_BROWSER": "1",
                   "AGENT_TEST_BROWSER_TABS_SESSIONS": "/x/auckland"}

            def opened(url, persona):
                args = ["open", "--port", port, "--url", url, "--task", "PR 7", "--persona", persona, "--owner", "auckland"]
                return run(args, env=env)

            def titles(want):
                for _ in range(50):
                    rows = json.loads(run(["list", "--port", port, "--owner", "auckland", "--json"], env=env).stdout)
                    got = sorted(r["title"] for r in rows if r["title"].startswith("▶ "))
                    if got == want:
                        break
                    time.sleep(0.1)
                return got

            sender = "\u25b6 PR 7 \u00b7 SENDER \u00b7 /two 402 [who=me] \u00b7 @auckland"
            friend = "\u25b6 PR 7 \u00b7 FRIEND \u00b7 /two 402 [] \u00b7 @auckland"
            import urllib.request
            initial = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list"))
            preserved = {p["id"] for p in initial if p.get("type") == "page"}
            first = opened(here + "/one", "SENDER")
            check(first.returncode == 0, "open must succeed: " + first.stderr)
            got = titles([sender])
            check(got == [sender], f"the label and the phone width must hold after the page moves on: {got}")
            again = opened(here + "/one", "SENDER")
            got = titles([sender])
            check(got == [sender] and again.stdout != first.stdout, f"the previous window must close: {got}")
            check(opened(here + "/two", "FRIEND").returncode == 0, "a second persona must open")
            got = titles([friend, sender])
            check(got == [friend, sender], f"each persona keeps its own window and its own cookies: {got}")
            bad = opened("http://127.0.0.1:1/", "SENDER")
            got = titles([friend, sender])
            check(bad.returncode == 1 and got == [friend, sender], f"a page that fails to load must leave nothing: {got}")
            after = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list"))
            check(preserved <= {p["id"] for p in after}, "open removed an initially unowned browser window")
        finally:
            browser.kill()
            browser.wait()
            site.shutdown()



def check_owned_open_cleanup_and_notice():
    from unittest.mock import patch
    import importlib.util, argparse, io
    spec = importlib.util.spec_from_file_location("walk_tabs", TOOL)
    tabs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tabs)
    own = label("PR 7", "SENDER", "new", "mine")
    old = label("PR 7", "SENDER", "old", "mine")
    foreign = label("PR 1", "", "foreign old", "other")
    found = [dict(id="new", title=own, url="http://walk.test/"), dict(id="old", title=old, url="http://walk.test/"),
             dict(id="foreign", title=foreign, url="http://walk.test/"), dict(id="blank", title="", url="about:blank")]
    read, write = os.pipe()
    os.write(write, b'{"id":"new"}\n')
    os.close(write)
    class Child:
        stdout = os.fdopen(read, "rb")
        def poll(self): return None
        def kill(self): check(False, "a ready keeper was killed")
        def wait(self, timeout): return 0
    closed = []
    def close(port, target):
        closed.append(target)
        # A refusal must be named but never block the walk.
        return False
    args = argparse.Namespace(owner="mine", task="PR 7", persona="SENDER", size="402x750", port=9222,
                              url="http://walk.test/", front=False)
    with patch.object(tabs, "pages", return_value=found), patch.object(tabs, "is_test_browser", return_value=True), \
         patch.object(tabs, "live_owners", return_value=set()), patch.object(tabs, "touch"), \
         patch.object(tabs.node_playwright, "find", return_value=(["fixture-sdk"], [])), \
         patch.object(tabs.subprocess, "Popen", return_value=Child()), patch.object(tabs, "close", side_effect=close), \
         patch("sys.stdout", new_callable=io.StringIO) as output:
        code = tabs.open_window(args)
        # It names a genuine earlier task as well as unknown windows on each step.
        step_pages = found + [dict(id="earlier", title=label("PR 1", "", "my earlier", "mine"), url="http://walk.test/")]
        with patch.object(tabs, "pages", return_value=step_pages):
            step = tabs.walk_step(args)
        text = output.getvalue()
    # A startup timeout reaps its own child and leaves every old target untouched.
    read, write = os.pipe()
    os.close(write)
    class TimeoutChild:
        stdout = os.fdopen(read, "rb")
        killed = False
        reaped = False
        def poll(self): return None
        def kill(self): self.killed = True
        def wait(self, timeout): self.reaped = True; return -9
    child = TimeoutChild()
    with patch.object(tabs, "pages", return_value=found), patch.object(tabs, "is_test_browser", return_value=True), \
         patch.object(tabs.node_playwright, "find", return_value=(["fixture-sdk"], [])), \
         patch.object(tabs.subprocess, "Popen", return_value=child), \
         patch.object(tabs.selectors, "DefaultSelector") as selector, patch.object(tabs, "close") as closer, \
         patch("sys.stderr", new_callable=io.StringIO):
        selector.return_value.__enter__.return_value.select.return_value = []
        check(tabs.open_window(args) == 1 and child.killed and child.reaped,
              "startup timeout failed to kill/reap only its keeper")
        closer.assert_not_called()

    check(closed == ["old"], "open closed a window without exact own label: " + repr(closed))
    check(code == step == 0 and "Walk window: " + own in text and "Leftover window: " + foreign in text
          and "my earlier" in text and "unlabelled window blank" in text, "leftovers blocked or vanished: " + text)


def main() -> int:
    for fn in (check_label_cli, check_sweep_closes_only_stale_tabs, check_label_survives_the_page, check_open_gives_one_labelled_window_per_persona, check_owned_open_cleanup_and_notice,
               check_ended_pass, check_launcher_records_use):
        fn()
    for msg in FAILURES:
        print("FAIL", msg)
    print("test-browser-tabs: " + ("OK" if not FAILURES else f"{len(FAILURES)} failure(s)"))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
