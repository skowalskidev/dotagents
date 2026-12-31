#!/usr/bin/env python3
"""visual-check.py self-test: --route with a missing file exits 2, --wait-for and --wait-timeout parse, a client-rendered
page that fetches its data after load fails without them and passes with --route and --wait-for, and a tall page whose later
region screenshots scroll earlier regions above the viewport still passes, and Chromium's media preload abort is not a
failed request while a missing media file and an aborted non-media request still fail, a page over the one-screenshot
area fails with its size and the split hint, a full-page capture Chromium cut short (flat colour below some row while the
page continues) is re-captured in tiles whose joined PNG matches a one-shot capture pixel for pixel, a page that really ends
in empty space keeps its PNG with no note, a failed re-capture becomes a warning note, and the Playwright lookup finds a sibling worktree's install and lists every
place searched on a miss (browser part skipped without Node Playwright; the media part without ffmpeg)."""
import functools
import http.server
import collections
import json
import os
import pathlib
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import zlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import node_playwright  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
TOOL = HERE / "visual-check.py"
PAGE = """<!doctype html><meta charset=utf-8><title>t</title><p>Loading</p>
<script>fetch('/data.json').then(r => r.json()).then(d => setTimeout(() => {
  document.body.insertAdjacentHTML('beforeend', '<div id=done style="width:300px;height:120px;background:repeating-linear-gradient(90deg,#c33 0 20px,#36c 20px 40px);color:#fff">' + d.label + '</div>');
}, 1500));</script>"""
# Every region sits inside the document; screenshotting the lower cards scrolls the header and early cards above the viewport.
TALL = """<!doctype html><meta charset=utf-8><title>tall</title><style>body{margin:0}
.head,.card{height:260px;margin:20px;background:repeating-linear-gradient(90deg,#c33 0 20px,#36c 20px 40px)}
.grid{display:flex;flex-wrap:wrap}.card{width:240px}</style>
<div class=head></div><div class=grid>""" + "<div class=card></div>" * 12 + "</div>"
INK = "<div style='height:120px;background:repeating-linear-gradient(90deg,#c33 0 20px,#36c 20px 40px)'></div>"
# A fetch cancelled mid-download fails with net::ERR_ABORTED, which must still count for a non-media request.
ABORTED_FETCH = ("<!doctype html><title>f</title>" + INK + "<script>const c=new AbortController();"
                 "fetch('/blob.bin',{signal:c.signal}).catch(()=>{});setTimeout(()=>c.abort(),5);</script>")
# The same abort on a fetch of a page this page links to is a link prefetch the framework dropped, not a failed load.
ABORTED_PREFETCH = ABORTED_FETCH.replace("<script>", "<a href='/blob.bin'>next</a><script>")
# A large download always under way, so one is still in flight when the check closes the page after its screenshot.
IN_FLIGHT_AT_CLOSE = ("<!doctype html><title>f</title>" + INK + "<script>"
                      "setInterval(()=>fetch('/blob.bin?'+Math.random()).catch(()=>{}),5);</script>")


PHONE_HEAD = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>t</title><style>body{margin:0;font:16px/1.4 sans-serif}"
              "button{height:44px}.x{position:absolute;right:12px;top:12px;width:44px}.tag{display:inline-block;background:#fd6;border-radius:9px;padding:2px 6px}</style>")
# A healthy phone page: a link in a line, a field drawn by its label, a fixed bar over what scrolls, and controls nobody is offered now.
PHONE_PAGE = PHONE_HEAD + INK + """<button class=x aria-label=Close>x</button><h1 style="font-size:24px;margin:16px">A plain headline</h1><p style="margin:16px">Text <a href="#a">with a link</a> in it.</p>
<label style="margin:16px;display:block"><input type=checkbox style="opacity:0;width:20px;height:20px"> Yes please</label><span class=tag style="margin:16px">Best value</span>
<div style="height:900px"></div><button style="margin:16px">Pay now</button><button disabled>Off</button><div aria-hidden=true><button>ghost</button></div>
<div style="position:fixed;left:0;right:0;bottom:0;height:50px;background:#eee"><button>Menu</button></div><div style="height:60px"></div>"""


SR_ONLY = "position:absolute;width:1px;height:1px;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap"

# Snow as pages draw it: a canvas in a box of its own over everything, lets taps through, clear but for its flakes. One flake lies on the middle of what it covers.
SNOW = ("<div style='position:absolute;inset:0;pointer-events:none;z-index:5'><canvas class=snow width=600 height=2400 style='position:absolute;inset:0;width:100%;height:100%;pointer-events:none'></canvas></div>"
        "<script>for (const c of document.querySelectorAll('.snow')) { const g = c.getContext('2d'); g.fillStyle = '#fff'; g.beginPath(); g.arc(300, 1200, 12, 0, 7); g.fill(); }</script>")
# Each control of the two pages below stands in a box of its own, with one thing over it.
HELD = """<script>
const on = (id) => document.getElementById(id), full = (id, how) => { const c = on(id), g = c.getContext('2d'); g.fillStyle = '#c33'; how(g, c); };
// The check itself marks a control before its tap and reads the mark after it: these pages wait for that moment, not for a clock.
const mark = (id, before, after) => { let v; Object.defineProperty(on(id), '__held', { configurable: true, get() { if (after) after(); return v; }, set(x) { v = x; if (before) before(); } }); };
const busy = (ms) => setTimeout(() => { const end = performance.now() + ms; while (performance.now() < end); }, 5);
const gl = (id, keep) => { const c = on(id), g = c.getContext('webgl', { preserveDrawingBuffer: keep }); if (!g) { if (!keep) c.width = 0; return; } g.clearColor(1, 0, 0, keep ? 0 : 1); g.clear(g.COLOR_BUFFER_BIT); };
</script>"""


def over(name, thing, key=""):
    return f"<div style='position:relative;height:44px;margin:0 16px 12px'><button id='{key}' style='width:200px'>{name}</button>{thing}</div>"


def drawing(key, size="width=100 height=22", style=""):
    return f"<canvas id={key} {size} style='position:absolute;left:0;top:0;width:200px;height:44px;pointer-events:none;{style}'></canvas>"


def chat(first, top):
    """A box that scrolls by itself, with a name that floats over its top edge and is no part of it."""
    return (f"<div style='position:relative;height:150px;margin:16px'><div class=log style='height:150px;overflow-y:auto'><p style='margin:0'>{first}</p>"
            + "".join(f"<p style='margin:0 0 12px'>{first} {i}</p>" for i in range(12)) + f"</div><div style='position:absolute;top:0;left:0'><b>Name of {first}</b></div></div>"
            f"<script>document.currentScript.previousElementSibling.firstChild.scrollTop = {top}</script>")


def newest_first(scroll):
    """A chat that opens at its newest line, as column-reverse builds it: its scroll position counts down from 0."""
    return ("<div style='position:relative;height:136px;margin:16px'><div style='height:136px;overflow-y:auto;display:flex;flex-direction:column-reverse'>"
            + "".join(f"<p style='flex:none;height:22px;line-height:22px;margin:0 0 12px'>Line back {i}</p>" for i in range(12)) + "</div><div style='position:absolute;top:0;left:0'><b>Name of back</b></div></div>"
            f"<script>document.currentScript.previousElementSibling.firstChild.scrollTop = {scroll}</script>")


FLAKES = "for (let i = 0; i < 16; i++) { g.beginPath(); g.arc(8 + i * 12, 6 + i * 13 % 33, 3, 0, 7); g.fill(); }"   # 5 percent of the button under it
# A page whose whole app is one scroll box: words lie on its heading and in the middle of its list from the moment it opens.
APP = (PHONE_HEAD + "<div style='position:relative;height:100vh'><div style='height:100%;overflow:auto'>" + INK * 2 + "<h1 style='font-size:18px;margin:20px 16px'>Your plan renews at 49 dollars</h1><button style='margin:16px'>Pay</button>"
       + "".join(f"<p style='margin:0 16px;line-height:24px'>Entry number {i}</p>" for i in range(60)) + "</div>"
       "<div style='position:absolute;left:20px;top:262px'>Free for a week</div><div style='position:absolute;left:20px;top:430px'>Only 9 dollars</div></div>")
# A person can tap and read everything here.
CALM = (PHONE_HEAD + INK + HELD + over("Snowed", SNOW) + over("Beside", drawing("beside", "width=20 height=44", "object-fit:contain;object-position:100% 50%"))
        + over("Passing", drawing("passing"), "p") + over("Kept", drawing("kept")) + over("Slow", "", "s") + chat("Hello", 22) + newest_first(0) + over("Dense", drawing("dense", "width=200 height=44")) + over("Slower", "", "r")
        # the last one: from its tap on, a bar floats over the middle of the screen, and the first try has no time left to scroll it free
        + over("Barred", "", "k") + "<div style='height:900px'></div><nav id=bar style='display:none;position:fixed;left:0;right:0;top:35%;height:30%;background:#eee'></nav>"
        + "<script>full('dense', (g) => { " + FLAKES + " }); full('beside', (g) => g.fillRect(0, 0, 20, 44)); full('passing', (g, c) => { g.fillRect(0, 0, 100, 22); mark('p', null, () => setTimeout(() => g.clearRect(0, 0, 100, 22), 60)); });"
          "gl('kept', true); mark('s', () => busy(1900)); mark('r', () => busy(5200));"
          "mark('k', () => { on('k').scrollIntoView({ block: 'center' }); on('bar').style.display = 'block'; const end = performance.now() + 3600, slow = () => { if (performance.now() < end) { busy(900); setTimeout(slow, 10); } }; slow(); });</script>")
# Here each thing stands in a person's way, next to its harmless twin above.
HURT = (PHONE_HEAD + INK + HELD + over("Painted", drawing("painted")) + over("Fitted", drawing("fitted", "width=20 height=44", "object-fit:cover")) + over("Moving", drawing("moving"))
        + over("Unread", drawing("unread")) + over("Sizeless", drawing("sizeless", "width=0 height=0")) + over("Boxed", "<div style='position:absolute;inset:0;background:#c33;pointer-events:none'></div>" + SNOW)
        + over("Pictured", "<img alt='' style='position:absolute;inset:0;width:200px;height:44px;pointer-events:none' src=\"data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' width='9' height='9'/>\">")
        + over("Busy", "<h1 style='position:absolute;inset:0;margin:0'></h1>", "b") + chat("Stuck", 0) + newest_first(-9999) + over("Patched", drawing("patched", "width=200 height=44"))
        + "<div style='position:relative;height:30px;margin:16px'><b style='position:absolute;left:0;top:0'>Under words</b>" + drawing("between", style="pointer-events:auto") + "<b style='position:absolute;left:4px;top:2px'>Upper words</b></div>"
        # words that lie over the whole of a box that scrolls: there is no free place in it
        + "<div style='position:relative;height:90px;margin:16px'><div style='height:90px;overflow:auto'>" + "".join(f"<p style='margin:0'>Row number {i}</p>" for i in range(20))
        + "</div><div style='position:absolute;top:0;left:0'>" + "".join(f"<p style='margin:0'>Veil number {i}</p>" for i in range(4)) + "</div></div>"
        + over("Dead", "", "d")  # the last one: from its tap on, the page is never free again
        + "<script>full('patched', (g) => g.fillRect(45, 0, 110, 44)); full('painted', (g) => g.fillRect(0, 0, 100, 22)); full('fitted', (g) => g.fillRect(0, 20, 20, 4)); gl('unread', false); mark('b', () => busy(4600)); mark('d', () => { const on = () => { busy(4600); setTimeout(on, 10); }; on(); });"
          # half of it is painted at any moment, never the same half for long
          "full('moving', (g) => { let at = 0; const draw = () => { g.clearRect(0, 0, 100, 22); g.fillRect(at % 2 ? 0 : 45, 0, 55, 22); at++; }; draw(); setInterval(draw, 90); }); full('between', () => {});</script>")


READ = []  # what the failed checks read


def phone_checks(root):
    """--phones: each fault a picture misses is named in both engines, a healthy page passes, and a shift against the page before is named."""
    from concurrent.futures import ThreadPoolExecutor
    root.mkdir()
    pages = {"good": PHONE_PAGE,
             "covered": PHONE_PAGE.replace('<h1 style="', '<h1 style="position:absolute;top:0;left:0;right:0;height:70px;'),
             "text": PHONE_PAGE.replace('<p style="margin:16px">', '<div style="margin:16px;height:20px;width:90px;overflow:hidden;white-space:nowrap">Everything in one long line</div>'
                                        '<h2 style="margin:0 16px">Second headline</h2><p style="margin:-30px 16px 0">').replace("<span class=tag style=\"", "<span class=tag style=\"width:50px;")
             # below the fold, centred by a transform, under a panel: it scrolls in, so it is owed a tap
             + "<div style='position:relative;height:120px'><button style='position:absolute;left:50%;top:20px;transform:translateX(-50%)'>Later</button><div style='position:absolute;inset:0;background:#c33'></div></div><div style='height:60px'></div>",
             "locked": PHONE_HEAD + "<style>html,body{height:100%;overflow:hidden}</style>" + INK + "<button>Top</button><div style='height:900px'></div><p>Terms far below</p><button>No thanks</button>",
             "wide": PHONE_PAGE.replace('<p style="margin:16px">', '<div style="width:520px;height:10px"></div><p style="margin:16px">'),
             "shifted": PHONE_PAGE.replace('<h1 style="', '<h1 style="padding-top:84px;').replace("<button>Menu</button>", ""),
             # Healthy too: a tall card partly under a fixed bar, a page behind an open dialog, words an opaque panel hides.
             # twenty buttons under a fixed bar on a page that scrolls smoothly: some are freed only once the scroll has arrived
             "smooth": PHONE_HEAD + "<style>html{scroll-behavior:smooth}</style>" + "".join(f"<button style='display:block;margin:0 16px 16px'>Item {i}</button>" for i in range(20))
             + "<div style='height:80px'></div><nav style='position:fixed;left:0;right:0;bottom:0;height:56px;background:#eee'><button>Menu</button></nav>",
             "bar": PHONE_PAGE.replace('<div style="height:900px"></div>', '<div style="height:900px"></div><a href="#b" style="display:block;height:560px">A tall card</a>')
                              .replace("bottom:0;height:50px", "bottom:0;height:200px").replace('<div style="height:60px"></div>', '<div style="height:240px"></div>'),
             "dialog": PHONE_PAGE + '<div role=dialog aria-modal=true style="position:fixed;inset:0;background:#fff;z-index:9"><button style="margin:80px">Yes</button></div>',
             "panel": PHONE_PAGE.replace('<p style="margin:16px">', '<div style="position:relative;height:0;z-index:3"><div style="position:absolute;left:0;right:0;top:-50px;height:44px;background:#fff">'
                                         'Panel words over it</div></div><p style="margin:16px">') + SNOW,
             # Healthy as people build them: parked skip links, a closed drawer and fold, a box drawn over its field, words for screen readers, big and small in one price.
             "usual": PHONE_PAGE.replace("bottom:0;height:50px", "bottom:0;z-index:1;height:50px").replace("<h1 ", "<a href='#m' style='position:absolute;left:-9999px'>Skip</a><a href='#m' style='position:absolute;top:0;left:8px;transform:translateY(-120%)'>Skip</a><h1 ", 1)
             + "<nav style='position:fixed;top:0;bottom:0;right:0;width:240px;transform:translateX(100%);background:#fff'><a href='#1'>Home</a></nav>"
               "<nav style='position:fixed;top:0;bottom:0;left:0;width:240px;transform:translateX(-100%);background:#fff'><a href='#2'>Help</a></nav>"
               "<div style='max-height:0;overflow:hidden'><p>Because. <a href='#x'>Read more</a></p></div><div role=dialog aria-modal=true style='position:fixed;inset:0;visibility:hidden'><button>Yes</button></div>"
               "<label style='display:flex;margin:16px;position:relative'><input type=checkbox style='position:absolute;opacity:0;width:20px;height:20px;margin:0'><span style='position:relative;width:20px;height:20px;background:#ddd'></span> I agree</label>"
               "<div style='margin:16px;padding:8px 12px;border:1px solid #999;border-radius:12px;width:140px'><span style='font-size:36px'>$9</span><span style='font-size:12px'>/month</span></div>"
               "<div style='position:relative;margin:16px'><button>Save</button><ul style='position:absolute;inset:0;margin:0;opacity:0;pointer-events:none;background:#fff'><li>Rename</li></ul></div>"
               f"<button style='margin:16px'>i<span style='{SR_ONLY}'><span>Close dialog now</span></span></button><div style='height:60px'></div>",
             "behind": PHONE_PAGE.replace('<p style="margin:16px">', '<div style="width:90px;overflow:hidden;white-space:nowrap">Everything in one long line</div><p style="margin:16px">')
             + '<div role=dialog aria-modal=true style="position:fixed;inset:0;background:#fff;z-index:9"><button style="margin:80px">Yes</button></div>',
             # Faults that hide: a headline that lets taps through, a field nobody sees under it, a banner that calls itself a dialog, shortened words on a button, words past the edge.
             "sly": PHONE_HEAD + "<style>body{overflow-x:hidden}</style><h1 style='position:absolute;top:0;left:0;right:0;height:60px;margin:0;pointer-events:none;background:#eef;z-index:2'>A very big headline that lies over</h1><button class=x aria-label=Close>x</button>"
             "<div style='height:80px'></div><div style='position:relative;height:60px'><h2 style='position:absolute;inset:0;margin:0;z-index:2'>Plans</h2><label style='display:block;height:44px;border:1px solid'>"
             f"<input type=radio style='{SR_ONLY}'> Yearly</label></div>" + INK + "<button style='font:16px sans-serif;margin:16px;width:140px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis'>Start for $99.99 a year</button><p style='width:520px;white-space:nowrap'>This price is nineteen dollars each month and renews every month until you cancel it</p>"
             "<div style='height:900px'></div><div role=dialog aria-modal=true style='position:fixed;left:0;right:0;bottom:0;background:#eee'><button>Accept</button></div>",
             "held": PHONE_HEAD + INK + "<button style='position:absolute;bottom:20px;left:16px;width:200px'>Restore purchase</button><div style='position:fixed;left:0;right:0;bottom:0;height:40px;background:#000'></div>",
             # a sheet with its own scroll, scrolled halfway: its X is above and its pay button, centred by a transform, below; both scroll in and both are covered
             "sheet": PHONE_HEAD + "<div style='position:fixed;inset:0;overflow:auto' id=s><div style='position:relative;height:60px'><button aria-label=Close>x</button><div style='position:absolute;inset:0;background:#c33'></div></div>" + INK
             + "<div style='height:1500px'></div><div style='position:relative;height:90px'><button style='position:absolute;left:50%;transform:translateX(-50%)'>Pay</button><div style='position:absolute;inset:0;background:#c33'></div></div></div><script>s.scrollTop=300</script>",
             "app": APP, "calm": CALM, "hurt": HURT,
             "empty": PHONE_HEAD + INK + "<p>Nothing to tap</p>"}
    pages["text twice"] = pages["text"].replace("<h2 ", '<div style="margin:16px;height:20px;width:90px;overflow:hidden;white-space:nowrap">Everything in one long line</div><h2 ', 1)
    for name, html in pages.items():
        assert name == "good" or html != PHONE_PAGE, name
        (root / (name + ".html")).write_text(html)
    page = lambda name: str(root / (name + ".html"))  # noqa: E731
    jobs = {name: [page(name)] for name in pages}
    jobs.update({"unnamed": [page("shifted"), "--against", page("good")], "all named": [page("shifted"), "--against", page("good"), "--moved", "*=taller headline", "--moved", "Menu=the bar has no menu"],
                 "star only": [page("shifted"), "--against", page("good"), "--moved", "*=taller headline"], "repair": [page("good"), "--against", page("covered")],
                 "old words": [page("text twice"), "--against", page("text twice"), "--tap-skip", "button=not of this case"], "one more": [page("text twice"), "--against", page("text"), "--moved", "*=longer", "--tap-skip", "button=not of this case"], "no page before": [page("good"), "--against", str(root / "nowhere.html")],
                 "skipped": [page("locked"), "--tap-skip", "button=swiped"]})
    del jobs["shifted"], jobs["text twice"], jobs["calm"], jobs["hurt"]   # the last two are read by a project's own test, below
    with ThreadPoolExecutor(3) as pool:
        got = dict(zip(jobs, pool.map(lambda kv: run(*kv[1], "--out", str(root / ("o-" + kv[0].replace(" ", "-"))), "--phones", cwd=str(root)), jobs.items())))
    if any("webkit did not launch" in r.stderr for r in got.values()):
        print("SKIP phone checks: " + got["good"].stderr.strip()[:200])
        # 2 wherever an engine was asked for. A page before that is no file ends the run with 1 before any engine is.
        return {"a missing engine is no pass": all(r.returncode == (1 if name == "no page before" else 2) for name, r in got.items())}
    rows = lambda name: [line for line in got[name].stdout.splitlines() if line.startswith(("| webkit", "| chromium"))]  # noqa: E731
    def every(name, *said):
        """Every phone's row says it; a miss prints what was read instead, so that a red run on another machine explains itself."""
        missed = [f"without {s!r}: {line[:400]}" for line in rows(name) for s in said if s not in line]
        if got[name].returncode != 1 or len(rows(name)) != 12 or missed:
            READ.append(f"READ {name}: rc {got[name].returncode}, {len(rows(name))} of 12 rows; " + "; ".join(missed[:3]) + got[name].stderr.strip()[-300:])
            return False
        return True
    def fine(*names):
        """Healthy pages pass; a miss prints the rows that failed."""
        for name in (red := [n for n in names if got[n].returncode]):
            READ.append(f"READ {name}: rc {got[name].returncode}; " + "; ".join(line[:400] for line in rows(name) if "| PASS |" not in line)[:900] + got[name].stderr.strip()[-300:])
        return not red
    last = lambda name: got[name].stdout.strip().splitlines()[-1]  # noqa: E731
    # The same check inside a project's own test: its rows give the same verdicts, and half a run is none.
    helper = run("--phone-helper", str(root / "phone.mjs"), cwd=str(root))
    (root / "spec.mjs").write_text("""import { createRequire } from "node:module"; import { writeFileSync } from "node:fs"; import { checkPhone, PHONES } from "./phone.mjs";
const pw = createRequire(import.meta.url)(process.argv[2]);
await Promise.all(["good", "covered", "calm", "hurt"].map(async (name) => { const rows = [];
  for (const engine of ["chromium", "webkit"]) { const b = await pw[engine].launch(), page = await (await b.newContext({ isMobile: true, hasTouch: true })).newPage();
    if (name === "calm") { const quick = b.newContext.bind(b); b.newContext = async () => { await new Promise((done) => setTimeout(done, 1200)); return quick(); }; }  // a slow machine
    for (const [width, height] of /good|covered/.test(name) ? PHONES : PHONES.slice(0, 1)) { await page.setViewportSize({ width, height }); await page.goto("file://" + process.argv[3] + "/" + name + ".html"); rows.push(await checkPhone(page)); }
    await b.close(); }
  writeFileSync(process.argv[3] + "/" + name + ".json", JSON.stringify(rows)); }));""")
    found, _ = node_playwright.find()
    ran = subprocess.run(["node", str(root / "spec.mjs"), found[0], str(root)], capture_output=True, text=True)
    half = json.loads((root / "good.json").read_text())[:6] if ran.returncode == 0 else []
    (root / "half.json").write_text(json.dumps(half))
    of_spec = {n: run(str(root / (n + ".json")), "--phones", "--out", str(root / ("s-" + n)), cwd=str(root)) for n in ("good", "covered", "half")}
    own = {n: json.loads((root / (n + ".json")).read_text()) if ran.returncode == 0 else [] for n in ("calm", "hurt")}

    def told(name, *said, field="problems"):
        """Both engines' rows of a project's own test say each of these."""
        missed = [f"{r['engine']} without {s!r}: {r[field]}" for r in own[name] for s in said if not any(s in x for x in r[field])]
        if missed or len(own[name]) != 2:
            READ.append(f"READ {name}: " + "; ".join(missed)[:1500] + ran.stderr.strip()[-300:])
        return len(own[name]) == 2 and not missed

    def silent(*words):
        said = [f"{r['engine']}: {x}" for r in own["calm"] for x in r["problems"] if any(w in x for w in words)]
        if said:
            READ.append("READ calm: " + "; ".join(said)[:1500])
        return len(own["calm"]) == 2 and not said
    blocked = lambda name: f'"{name}" cannot be tapped: covered at '  # noqa: E731
    logged = [json.loads(line) for line in (root / "checks.jsonl").read_text().splitlines()]
    return {
        "a project's own test gives the same verdicts": helper.returncode == 0 and ran.returncode == 0 and of_spec["good"].returncode == 0
        and of_spec["good"].stdout.strip().splitlines()[-1] == last("good") and of_spec["covered"].stdout.count('"Close" cannot be tapped') == 12,
        "a clear canvas, one flake, a passing drawing and a picture beside a control are no fault": silent('"Snowed"', '"Beside"', '"Passing"', '"Kept"'),
        "a canvas painted over a control is found, still, fitted or moving": told("hurt", *map(blocked, ("Painted", "Fitted", "Moving"))),
        "a drawn patch between the five points is found, dense snow is no fault": told("hurt", '"Patched" cannot be tapped: 5') and silent('"Dense"'),
        "words on a heading and over a list of an app that is one scroll box are found": every("app", 'text on top of text: "Your plan renews at 49 dollars" and "Free for a week"', 'and "Only 9 dollars"'),
        "a canvas that cannot be read counts as painted": told("hurt", *map(blocked, ("Unread", "Sizeless"))),
        "a solid box under a clear canvas and a picture are found": told("hurt", *map(blocked, ("Boxed", "Pictured"))),
        "words that scroll out from under a name outside their box are no fault": silent("text on top of text"),
        "words no scrolling frees are found": told("hurt", 'text on top of text: "Stuck" and "Name of Stuck"', 'text on top of text: "Row number 1" and "Veil number 1"', '"Line back 11" and "Name of back"'),
        "words on words with a clear canvas between them are found": told("hurt", 'text on top of text: "Under words" and "Upper words"'),
        "a tap that comes late passes and is noted": silent('"Slow"') and told("calm", '"Slow" was slow', field="notes"),
        "a control that is late because the machine is slow passes and is noted": silent('"Slower"') and told("calm", '"Slower" was slow, and so is this machine', field="notes"),
        "a bar the first try had no time to scroll away is no fault": silent('"Barred"'),
        "what lies over a control of a busy page is named": told("hurt", '"Busy" cannot be tapped: covered at 5 of 5 points by h1'),
        "a control that never answers is found": told("hurt", '"Dead" cannot be tapped: elementHandle.click: Timeout'),
        "nothing else is said of either page": silent("") and all(len(r["problems"]) == 17 for r in own["hurt"]),
        "a run in one engine is no check": of_spec["half"].returncode == 2 and "lacks webkit 320x568" in of_spec["half"].stderr,
        "a healthy phone page passes in both engines at six sizes": fine("good") and len(rows("good")) == 12 and all("| PASS" in line for line in rows("good")),
        "its last line is the one the PR carries": last("good").startswith("Phones checked: 320x568, 360x640, 375x667, 390x844, 402x874, 430x932 in WebKit and Chromium; 1 states; 60 taps; 0 of 12 rows failing; moved: not compared"),
        "a bar, a smooth scroll, a dialog, a panel and snow over other things are no fault": fine("bar", "smooth", "dialog", "panel"),
        "parked, folded and drawn-over controls and one price in two sizes are no fault": fine("usual"),
        "what is closed or parked is named": "Not tapped, closed or parked off the screen: Help, Home, Read more, Skip" in got["usual"].stdout,
        "a covered X and pay button of a sheet that scrolls by itself are found": every("sheet", '"Close" cannot be tapped: covered', '"Pay" cannot be tapped: covered'),
        "words behind an open dialog are not read": fine("behind"),
        "a fault that lets taps through, hides its field or shortens a button is found": every("sly", '"Close" cannot be tapped: covered', '"Yearly" cannot be tapped: covered', 'text cut on its button: "Start for', 'text runs off the screen: "This price'),
        "a bar over part of a button on a page that does not scroll is found": every("held", '"Restore purchase" cannot be tapped: covered at 2 of 5 points'),
        "words cut before too are listed, not failed": fine("old words") and 'text faults from before: text cut: "Everything in one long line" (2 places)' in last("old words"),
        "the same words cut in one more place fail": every("one more", 'text cut: "Everything in one long line" (2 places)'),
        "a page before that does not open is no comparison": got["no page before"].returncode != 0,
        "each check leaves one row, no more": sorted((r["taps"], r["failing"]) for r in logged if r["t"] == "phones-check" and r["own_test"]) == [(60, 0), (60, 12)],
        "a close button under a headline is found": every("covered", '"Close" cannot be tapped: covered'),
        "cut text, a tag on two lines and text on text are found": every("text", 'text cut: "Everything in one long line"', 'inside its tag or button: "Best value"', "text on top of text", '"Later" cannot be tapped: covered'),
        "what a page without scrolling hides is found": every("locked", '"No thanks" cannot be tapped: out of reach: body', 'does not scroll: "Terms far below"'),
        "a page that scrolls sideways is found": every("wide", "sideways"),
        "a page with nothing to tap is no pass": every("empty", "no control found to tap"),
        "a shift and a lost control fail": every("unnamed", '"Pay now" moved 84px down against the page before', '"Menu" is gone against the page before') and "NOT NAMED" in last("unnamed"),
        "a named shift passes and stays listed": got["all named"].returncode == 0 and "Pay now moved 84px down (taller headline)" in last("all named") and "Menu is gone (the bar has no menu)" in last("all named"),
        "the star covers shifts, never a lost control": every("star only", '"Menu" is gone against') and '"Pay now" moved 84px down against' not in got["star only"].stdout,
        "a repair of a broken size is not a shift": got["repair"].returncode == 0 and "moved: none (0 of 12 rows compared; the others" in last("repair"),
        "an exception is printed with its reason": every("skipped", "not tapped: button (swiped)") and "cannot be tapped" not in got["skipped"].stdout,
    }


def run(*args: str, cwd: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(pathlib.Path(cwd) / 'checks.jsonl'))   # never the live log
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, cwd=cwd, env=env)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    def handle_error(self, *args):
        """A closed browser cuts its connection. That traceback stood last in a red run and looked like the fault (31 Dec 2026)."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(*args)


def write_png(path, width, bands):
    """Write exact RGBA fixtures without depending on Pillow or a browser-sized canvas."""
    height = sum(repeat for _, repeat in bands)
    compressor = zlib.compressobj()
    payload = []
    for row, repeat in bands:
        assert len(row) == width * 4
        for _ in range(repeat):
            payload.append(compressor.compress(b'\0' + row))
    payload.append(compressor.flush())
    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))
    path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', width, height, 8, 6, 0, 0, 0))
                     + chunk(b'IDAT', b''.join(payload)) + chunk(b'IEND', b''))


def reference_ink(width, rows, inset):
    """Original full-image metric, computed independently for small opaque fixtures."""
    x0, y0 = int(width * inset), int(len(rows) * inset)
    cw, ch = max(1, width - 2 * x0), max(1, len(rows) - 2 * y0)
    pixels = [tuple(row[4*x:4*x+3]) for row in rows[y0:y0+ch] for x in range(x0, x0+cw)]
    mode = collections.Counter(pixels).most_common(1)[0][0]
    return sum(any(abs(a-b) > 8 for a, b in zip(pixel, mode)) for pixel in pixels) / len(pixels)


def ink_checks(root):
    """Exercise the production ink function in one browser, including canvas-limit regressions."""
    white, black = bytes((255, 255, 255, 255)), bytes((0, 0, 0, 255))
    cases = []
    def case(name, width, bands, inset, expected):
        path = root / (name + '.png')
        write_png(path, width, bands)
        cases.append(dict(name=name, file=str(path), inset=inset, expected=expected))
    height = 100259
    case('tall blank', 13, [(white * 13, height)], 0, 0)
    case('tall global mode', 13, [(white * 13, 50000), (black * 13, height-50000)], 0, 50000/height)
    inset = int(height * .12)
    case('tall inset', 13, [(white * 13, 50000), (black * 13, height-50000)], .12,
         (50000-inset)/(height-2*inset))
    case('wide global mode', height, [(white*50000 + black*(height-50000), 3)], 0, 50000/height)
    case('wide blank', height, [(bytes((127, 127, 127, 255))*height, 1)], 0, 0)
    case('single pixel', 1, [(white, 1)], .12, 0)
    # A colour seen in a later tile can precede another colour in row-major order.
    a, b, near, far = [bytes((r, 0, 0, 255)) for r in (0, 20, 8, 200)]
    tie_rows = [near*1024+a*1024, b*1024+a*1024, b*1024+far*1024]
    case('row-major mode tie', 2048, [(row, 1) for row in tie_rows], 0, .5)
    small = [b''.join(bytes(((x*7+y*11) % 31, (x+y) % 19, 100, 255))
                      if (x+y) % 5 == 0 else bytes((8, 8, 100, 255)) for x in range(37))
             for y in range(29)]
    for value in (0, .12):
        case('small equivalence ' + str(value), 37, [(row, 1) for row in small], value,
             reference_ink(37, small, value))
    # A reused canvas must clear the prior tile before drawing transparent pixels.
    case('transparent tile reset', 13, [(white*13, 1024), (bytes(4)*13, 1024)], 0, .5)
    # The runner opens `try {` around its browser work before `ink`; the cut leaves exactly that block open.
    prefix = runner_prefix()
    if prefix is None:
        print('runner prefix does not end inside its one try block; update this test')
        return {'pixel metric regressions': False}
    script = root / 'ink-tests.mjs'
    script.write_text(prefix + r'''
const results = {};
try {
  for (const test of job.cases) {
    const actual = await ink(readFileSync(test.file), test.inset);
    results[test.name] = Math.abs(actual - test.expected) < 1e-12;
    if (!results[test.name]) console.error(`${test.name}: expected ${test.expected}, got ${actual}`);
  }
  await probe.evaluate(() => {
    window.originalLost = CanvasRenderingContext2D.prototype.isContextLost;
    CanvasRenderingContext2D.prototype.isContextLost = () => true;
  });
  try { await ink(readFileSync(job.cases[5].file), 0); results['lost context is an error'] = false; }
  catch (e) { results['lost context is an error'] = e.message.includes('ink canvas read failed'); }
  finally { await probe.evaluate(() => { CanvasRenderingContext2D.prototype.isContextLost = window.originalLost; }); }
} finally { await browser.close(); }
console.log(JSON.stringify(results));
process.exit(Object.values(results).every(Boolean) ? 0 : 1);
} finally {}
''')
    job = root / 'ink-job.json'
    job.write_text(json.dumps(dict(outdir=str(root), cases=cases, playwright=node_playwright.find()[0])))
    result = subprocess.run(['node', str(script), str(job)], capture_output=True, text=True, timeout=90)
    if result.returncode:
        print(result.stdout + result.stderr)
        return {'pixel metric regressions': False}
    return json.loads(result.stdout.strip().splitlines()[-1])


def runner_prefix():
    """NODE_RUNNER up to its row loop: the helpers, inside the runner's one open try block."""
    prefix = runpy.run_path(str(TOOL))['NODE_RUNNER'].split('// Why an element', 1)[0]
    return prefix if prefix.count('{') - prefix.count('}') == 1 else None


def png_valid(path):
    """Every chunk CRC holds and IDAT inflates to exactly height x (1 + width x bytes per pixel)."""
    data, i, idat, head = path.read_bytes(), 8, b'', None
    while i < len(data):
        n, kind = struct.unpack('!I', data[i:i + 4])[0], data[i + 4:i + 8]
        body = data[i + 8:i + 8 + n]
        if struct.unpack('!I', data[i + 8 + n:i + 12 + n])[0] != zlib.crc32(kind + body):
            return False
        head = body if kind == b'IHDR' else head
        idat += body if kind == b'IDAT' else b''
        i += 12 + n
    w, h, _, ct = struct.unpack('!2I2B', head[:10])
    return len(zlib.decompress(idat)) == h * (1 + w * {0: 1, 2: 3, 4: 2, 6: 4}[ct])


def truncation_checks(root):
    """A cut capture is detected and re-captured in tiles; a real empty bottom and a failed re-capture are told apart."""
    prefix = runner_prefix()
    if prefix is None:
        print('runner prefix does not end inside its one try block; update this test')
        return {'truncated capture checks': False}
    root.mkdir()
    grey, red = bytes((243, 243, 243, 255)), bytes((204, 51, 51, 255))
    # What Chromium returned for the cut board: full size, content only near the top, one flat colour below.
    write_png(root / 'cut.png', 400, [(red * 400, 40), (grey * 400, 360)] * 15 + [(grey * 400, 14000)])
    stripes = 'background:repeating-linear-gradient(180deg,#c33 0 40px,#f3f3f3 40px 400px)'
    (root / 'full.html').write_text(f'<style>body{{margin:0}}div{{width:400px;height:20000px;{stripes}}}</style><div></div>')
    (root / 'empty-end.html').write_text(f'<style>body{{margin:0;background:#f3f3f3}}div{{width:400px;height:6000px;{stripes}}}'
                                         'i{display:block;height:14000px}</style><div></div><i></i>')
    (root / 'diagonal.html').write_text('<style>body{margin:0}div{width:300px;height:5000px;background:repeating-linear-gradient('
                                        '45deg,#c33 0 13px,#36c 13px 29px,#fff 29px 31px)}</style><div>text</div>')
    script = root / 'truncation.mjs'
    script.write_text(prefix + r'''
const { readdirSync } = await import("node:fs");
const decode = (buf) => {
  const t = pngParts(buf), bpp = { 0: 1, 2: 3, 4: 2, 6: 4 }[t.ct], stride = t.w * bpp, out = Buffer.alloc(t.h * stride);
  for (let y = 0; y < t.h; y++) {
    const f = t.raw[y * (stride + 1)];
    for (let x = 0; x < stride; x++) {
      const a = x >= bpp ? out[y * stride + x - bpp] : 0, b = y ? out[(y - 1) * stride + x] : 0;
      const c = x >= bpp && y ? out[(y - 1) * stride + x - bpp] : 0, p = a + b - c;
      const pred = [0, a, b, (a + b) >> 1, Math.abs(p - a) <= Math.abs(p - b) && Math.abs(p - a) <= Math.abs(p - c) ? a : Math.abs(p - b) <= Math.abs(p - c) ? b : c][f];
      out[y * stride + x] = (t.raw[y * (stride + 1) + 1 + x] + pred) & 255;
    }
  }
  return { w: t.w, h: t.h, ct: t.ct, px: out };
};
const results = {};
const open = async (name, w) => { const p = await browser.newPage({ viewport: { width: w, height: 900 }, deviceScaleFactor: 1 }); await p.goto("file://" + join(job.root, name)); return p; };
const fake = (p, clipFails) => { const real = p.screenshot.bind(p); p.screenshot = async (o) => {
  if (o.clip) { if (clipFails) throw new Error("tile capture refused"); return real(o); }
  const cut = readFileSync(join(job.root, "cut.png")); writeFileSync(o.path, cut); return cut; }; return p; };
try {
  let p = await open("diagonal.html", 300);
  const one = decode(await p.screenshot({ fullPage: true }));
  const n = await captureTiles(p, join(job.root, "joined.png"), 300, 5000, 777);
  const joined = decode(readFileSync(join(job.root, "joined.png")));
  results["tiles join into the one-shot capture pixel for pixel"] = n === 7 && joined.w === 300 && joined.h === 5000 && joined.ct === one.ct && joined.px.equals(one.px);
  await p.close();
  p = fake(await open("full.html", 400), false);
  let out = join(job.root, "cut-shot.png"), r = await fullPageShot(p, out, 900, "HINT");
  let again = decode(readFileSync(out));
  results["a cut capture is re-captured in tiles and noted"] = r.note.startsWith("Chromium cut the full-page capture at y=5640 of 20000 px")
    && r.scan.flatFrom === 19640 && again.h === 20000 && again.w === 400;
  results["re-capture leaves no tiled scratch file"] = !readdirSync(job.root).some((f) => f.endsWith(".tiled.png"));
  await p.close();
  p = await open("empty-end.html", 400);
  out = join(job.root, "empty-end-shot.png"); r = await fullPageShot(p, out, 900, "HINT");
  results["a page that ends in empty space keeps its PNG with no note"] = r.note === "" && r.scan.flatFrom === 5640
    && !readdirSync(job.root).some((f) => f.endsWith(".tiled.png"));
  await p.close();
  p = fake(await open("full.html", 400), true);
  out = join(job.root, "refused-shot.png"); r = await fullPageShot(p, out, 900, "HINT");
  results["a failed re-capture is a warning naming the band and the fix"] = r.note.startsWith("warning: the full-page PNG is one flat colour from y=5640 to 20000 px")
    && r.note.includes("tile capture refused") && r.note.endsWith("Fix: HINT") && readFileSync(out).equals(readFileSync(join(job.root, "cut.png")))
    && !readdirSync(job.root).some((f) => f.endsWith(".tiled.png"));
  await p.close();
} finally { await browser.close(); }
console.log(JSON.stringify(results));
} finally {}
''')
    job = root / 'truncation-job.json'
    job.write_text(json.dumps(dict(outdir=str(root), root=str(root), playwright=node_playwright.find()[0])))
    result = subprocess.run(['node', str(script), str(job)], capture_output=True, text=True, timeout=180)
    try:
        checks = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        print(result.stdout + result.stderr)
        return {'truncated capture checks': False}
    checks['the joined PNG has valid chunks and exact scanline data'] = png_valid(root / 'joined.png')
    return checks


def discovery_checks(root) -> dict:
    """Playwright lookup without a browser: a sibling worktree's install is found, the current directory's wins, and a
    miss lists every place searched."""
    checks = {}
    git = lambda *a, cwd: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a],
                                         cwd=cwd, check=True, capture_output=True)
    main_wt, sibling = root / "repo", root / "repo-sibling"
    (main_wt / "web").mkdir(parents=True)
    (main_wt / "web" / "package.json").write_text("{}")
    git("init", "-q", cwd=main_wt)
    git("add", "-A", cwd=main_wt)
    git("commit", "-qm", "init", cwd=main_wt)
    git("worktree", "add", "-q", str(sibling), cwd=main_wt)
    pkg = sibling / "web" / "node_modules" / "playwright"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text("{}")
    env = {"HOME": str(root / "home")}
    real_npm = node_playwright._npm_root
    node_playwright._npm_root = lambda: []
    try:
        found, _ = node_playwright.find(main_wt / "web", env)
        checks["finds Playwright installed in a sibling worktree"] = found[:1] == [str(pkg.resolve())]
        local = main_wt / "web" / "node_modules" / "playwright-core"
        local.mkdir(parents=True)
        (local / "package.json").write_text("{}")
        found, _ = node_playwright.find(main_wt / "web", env)
        checks["the current directory's install comes first"] = found[:1] == [str(local.resolve())]
        explicit = root / "explicit" / "playwright"
        explicit.mkdir(parents=True)
        (explicit / "package.json").write_text("{}")
        found, _ = node_playwright.find(main_wt / "web", {**env, "MOCKUP_SHOTS_NODE_MODULES": str(root / "explicit")})
        checks["MOCKUP_SHOTS_NODE_MODULES comes first"] = found[:1] == [str(explicit)]
        (root / "outside").mkdir()
        found, groups = node_playwright.find(root / "outside", env)
        msg = node_playwright.not_found_message(groups)
        nvm_old = root / "home" / ".nvm" / "versions" / "node" / "v9.0.0" / "lib" / "node_modules" / "playwright"
        nvm_new = root / "home" / ".nvm" / "versions" / "node" / "v24.21.0" / "lib" / "node_modules" / "playwright"
        for pkg_dir in (nvm_old, nvm_new):
            pkg_dir.mkdir(parents=True)
            (pkg_dir / "package.json").write_text("{}")
        nvm_found, _ = node_playwright.find(root / "outside", env)
        checks["an nvm-installed Node's global Playwright is found, newest version first"] = (
            nvm_found[:2] == [str(nvm_new), str(nvm_old)])
        fnm = root / "fnm-home" / ".local/share/fnm/node-versions/v24.22.3/installation/lib/node_modules/playwright"
        fnm.mkdir(parents=True)
        (fnm / "package.json").write_text("{}")
        (root / "fnm-home/.local/share/fnm/node-versions/v26.13.1").mkdir()
        checks["a Playwright left under an older fnm Node is still found"] = (
            node_playwright.find(root / "outside", {**env, "HOME": str(root / "fnm-home")})[0][:1] == [str(fnm)])
        node_bin = root / "fnm-home" / "bin"
        node_bin.mkdir()
        (node_bin / "node").write_text("#!/bin/sh\n")
        (node_bin / "node").chmod(0o755)
        seen = {**env, "HOME": str(root / "fnm-home"), "PATH": str(node_bin)}
        checks["the host probe needs both node and its Playwright"] = (
            node_playwright.installed_globally(seen) and not node_playwright.installed_globally({**seen, "PATH": "/nonexistent"})
            and not node_playwright.installed_globally({**seen, "HOME": str(root / "outside")}))
        checks["a miss lists every place searched and the fix"] = (
            found == [] and msg.startswith(node_playwright.NOT_FOUND) and "current directory and parents" in msg
            and "not in a git repo" in msg and "MOCKUP_SHOTS_NODE_MODULES" in msg
            and "npm install -g playwright && npx playwright install chromium" in msg)
    finally:
        node_playwright._npm_root = real_npm
    return checks


def main() -> int:
    checks = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        checks.update(discovery_checks(root / "discovery"))
        (root / "index.html").write_text(PAGE)
        (root / "data.json").write_text('{"label": "loaded"}')
        usage = run(str(root / "index.html"), "--out", str(root / "o1"), "--route", "**/data.json=missing.json", cwd=tmp)
        checks["missing route file exits 2"] = usage.returncode == 2 and "fixture file not found" in usage.stderr
        usage = run(str(root / "index.html"), "--out", str(root / "o2"), "--route", "nofile", cwd=tmp)
        checks["route without = exits 2"] = usage.returncode == 2 and "GLOB=FILE" in usage.stderr
        # Served from a directory without data.json so the page's fetch only succeeds through --route.
        site = root / "site"
        site.mkdir()
        (site / "index.html").write_text(PAGE)
        fixture = root / "fixture.json"
        fixture.write_text('{"label": "loaded"}')
        handler = functools.partial(Quiet, directory=str(site))
        server = Server(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        try:
            base = ["--region", "#done", "--expect", "loaded"]
            gap = run(url, "--out", str(root / "o3"), *base, cwd=tmp)
            if gap.returncode == 2 and node_playwright.NOT_FOUND in gap.stderr:
                print("SKIP browser checks (Node Playwright unavailable): " + gap.stderr.strip())
            else:
                checks.update(ink_checks(root))
                checks.update(truncation_checks(root / "truncation"))
                checks.update(phone_checks(root / "phones"))
                checks["fails without --route and --wait-for"] = gap.returncode == 1
                ok = run(url, "--out", str(root / "o4"), "--route", "**/data.json=fixture.json", "--wait-for", "#done", *base, cwd=tmp)
                checks["passes with --route and --wait-for"] = ok.returncode == 0 and "| PASS" in ok.stdout
                late = run(url, "--out", str(root / "o5"), "--route", "**/data.json=fixture.json", *base, cwd=tmp)
                checks["fails with --route alone (data renders after load)"] = late.returncode == 1
                miss = run(url, "--out", str(root / "o6"), "--wait-for", "#never", "--wait-timeout", "500", cwd=tmp)
                checks["wait-for timeout fails the row, no crash"] = miss.returncode == 1 and "wait-for timed out: #never" in miss.stdout
                (root / "tall.html").write_text(TALL)
                tall = run(str(root / "tall.html"), "--out", str(root / "o7"), "--viewport", "600x400", "--region", ".card", "--region", ".head", "--visible", ".card", cwd=tmp)
                checks["regions scrolled above the viewport still count as inside the document"] = tall.returncode == 0 and "outside the document" not in tall.stdout
                huge = root / 'huge.html'
                huge.write_text('<style>body{margin:0;height:100259px;background:#777}i{position:absolute;'
                                'top:90000px;width:16px;height:10259px;background:white}</style><i></i>')
                visible = run(str(huge), '--out', str(root / 'huge-visible'), '--viewport', '16x200', cwd=tmp)
                checks['canvas-limit height with ink passes the page gate'] = visible.returncode == 0
                huge.write_text('<style>body{margin:0;height:100259px;background:#777}</style>')
                blank = run(str(huge), '--out', str(root / 'huge-blank'), '--viewport', '16x200', cwd=tmp)
                checks['canvas-limit height without ink fails the page gate'] = blank.returncode == 1 and 'page blank' in blank.stdout
                # Over the one-screenshot area: fails fast with the size and the fix, keeps a viewport PNG, still checks regions.
                oversized = root / "oversized.html"
                oversized.write_text("<style>body{margin:0}div{width:30000px;height:20000px;"
                                     "background:repeating-linear-gradient(90deg,#c33 0 20px,#36c 20px 40px)}</style><div id=big></div>")
                over = run(str(oversized), "--out", str(root / "o-over"), "--visible", "#big", cwd=tmp)
                checks["an oversized page fails with its size and the default split hint"] = (
                    over.returncode == 1 and "full page 30000x20000 px (600 Mpx) is over the 527 Mpx one-screenshot limit: split it into smaller pages" in over.stdout
                    and (root / "o-over" / "1440x900-default.png").is_file() and "| 1 |" in over.stdout)
                hinted = run(str(oversized), "--out", str(root / "o-over2"), "--split-hint", "split the board", cwd=tmp)
                checks["--split-hint names the caller's fix"] = hinted.returncode == 1 and "one-screenshot limit: split the board" in hinted.stdout
                (site / "blob.bin").write_bytes(b"\0" * 3_000_000)
                (site / "aborted.html").write_text(ABORTED_FETCH)
                aborted = run(url + "aborted.html", "--out", str(root / "o-aborted"), cwd=tmp)
                checks["an aborted non-media request still fails"] = aborted.returncode == 1 and "request failed (net::ERR_ABORTED)" in aborted.stdout
                (site / "prefetch.html").write_text(ABORTED_PREFETCH)
                prefetch = run(url + "prefetch.html", "--out", str(root / "o-prefetch"), cwd=tmp)
                checks["an aborted fetch of a linked page is not a failed request"] = prefetch.returncode == 0 and "request failed" not in prefetch.stdout
                (site / "inflight.html").write_text(IN_FLIGHT_AT_CLOSE)
                inflight = run(url + "inflight.html", "--out", str(root / "o-inflight"), cwd=tmp)
                checks["a request cut off by closing the page is not a failed request"] = inflight.returncode == 0 and "request failed" not in inflight.stdout
                if shutil.which("ffmpeg"):
                    # About 2 MB: large enough that Chromium cancels the preload and re-requests by range.
                    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25",
                                    "-t", "8", "-c:v", "libx264", "-preset", "veryfast", "-crf", "25", "-pix_fmt", "yuv420p",
                                    "-movflags", "+faststart", str(root / "clip.mp4")], check=True)
                    video = lambda src: f"<!doctype html><title>v</title>{INK}<video controls preload=metadata src={src} width=320 height=180></video>"
                    (root / "clip.html").write_text(video("clip.mp4"))
                    (root / "nofile.html").write_text(video("nope.mp4"))
                    clip = run(str(root / "clip.html"), "--out", str(root / "o-clip"), "--visible", "video", cwd=tmp)
                    checks["a media preload abort is not a failed request"] = clip.returncode == 0 and "request failed" not in clip.stdout
                    nofile = run(str(root / "nofile.html"), "--out", str(root / "o-nofile"), cwd=tmp)
                    checks["a missing media file still fails, naming the error and file"] = (
                        nofile.returncode == 1 and "request failed (net::ERR_FILE_NOT_FOUND)" in nofile.stdout and "nope.mp4" in nofile.stdout)
                else:
                    print("SKIP media checks (ffmpeg unavailable)")
        finally:
            server.shutdown()
    bad = [k for k, ok in checks.items() if not ok]
    for k, ok in checks.items():
        print(("PASS " if ok else "FAIL ") + k)
    print("\n".join(READ))  # last, where a reader of the end still sees it
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
