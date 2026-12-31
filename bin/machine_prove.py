#!/usr/bin/env python3
"""The end of a machine's setup: one real job of each kind of work, run on the machine itself, printed as rows of its pass table.

  machine_prove.py <repo dir> [--only stack,web] [--out DIR]    on the machine, as the agents' user; exit 0 when every row passes

The rows go to DIR/pass-table.md, each with the number of the check it proves in references/remote-machine-setup.md § 7; the machine's whole table
is for `machine_allocator.py set-state --state ready --pass-table`. A kind that the repo or the platform has not is named under the table.
The stack takes local test data only: no key is read, nothing is paid or sent. It stops what it started.
"""
# mainstream: one smoke check per capability after provisioning, as Ansible's `assert` and Chef InSpec do it, https://docs.chef.io/inspec/
import argparse
import json
import os
from pathlib import Path
import shlex
import secrets
import signal
import subprocess
import sys
import time
import urllib.request

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import host_platform  # noqa: E402
import node_playwright  # noqa: E402

CAP = f"python3 {shlex.quote(str(BIN / 'local-capacity.py'))}"
ASK = "Read-only question, change nothing: answer with nothing but the one word in the file $OUT/word"  # a new word each time, so only a real reading passes
FILM = 'import { createRequire } from "node:module"\n' + node_playwright.LAUNCH_JS + r"""
const [, url, out, dirs] = process.argv
const browser = await launchChromium(JSON.parse(dirs)), size = { width: 402, height: 874 }
const context = await browser.newContext({ viewport: size, recordVideo: { dir: out, size } }), page = await context.newPage()
const answer = await page.goto(url, { waitUntil: 'load', timeout: 120000 }); await page.waitForTimeout(5000)
await page.screenshot({ path: out + '/web.png' }); const words = (await page.locator('body').innerText()).trim()
await context.close(); await page.video().saveAs(out + '/web.webm'); await browser.close()
if (!answer.ok() || words.length < 20) throw new Error('HTTP ' + answer.status() + ', ' + words.length + ' characters on the page')
"""
# Boots, installs and opens in the leased command itself: the lease shuts the simulator down at its end.
PHONE = r"""set -e; npm run local:ios -- --no-window --device "$DEVICE"; sleep 15
xcrun simctl io "$DEVICE" recordVideo --codec h264 --force "$OUT/iphone.mp4" & film=$!; sleep 6
xcrun simctl io "$DEVICE" screenshot "$OUT/iphone.png"; kill -INT $film; wait $film || true; [ -s "$OUT/iphone.mp4" ]"""


def smallest(repo, *patterns):
    """The smallest tracked test of a kind: a real one of the project that takes seconds."""
    found = subprocess.run(["git", "ls-files", "--", *patterns], cwd=repo, capture_output=True, text=True).stdout.splitlines()
    return min(found, key=lambda f: (repo / f).stat().st_size, default=None)


def jobs(repo, out):
    """[(name, kind of work, command or None when there is no such work here, why)], in the order they build on each other."""
    scripts = json.loads((repo / "package.json").read_text()).get("scripts", {}) if (repo / "package.json").exists() else {}
    web, functions, database = (smallest(repo, p) for p in ("*.test.ts", "supabase/functions/*_test.ts", "db/*_test.ts"))
    site = next((p for p in (repo / web).parents if (p / "package.json").exists()), None) if web else None
    stack, walk, here = "local:up" in scripts, "local:web" in scripts, shlex.quote(str(repo))
    phone, film = host_platform.has("ios-simulator") and "local:ios" in scripts, f"ffmpeg -v error -y -i {out}/web.webm -pix_fmt yuv420p {out}/web.mp4 && test -s {out}/web.mp4"
    return [
        ("web", "web unit test", site and f"cd {shlex.quote(str(site))} && {{ [ -d node_modules ] || npm ci --no-audit --no-fund; }} && npx vitest run {(repo / web).relative_to(site)}"),
        ("functions", "functions test (deno)", functions and f"deno test -A {functions}"),
        ("database", "database test (deno)", database and f"deno test -A {database}"),
        ("stack", "local stack in containers", f"{CAP} stack-start --owner machine-prove --workspace {here} -- npm run local:up && npm run local:status && docker ps" if stack
         else "docker run --rm hello-world" if host_platform.has("docker") else None),
        ("browser", "browser walk on the stack", stack and walk and f'node --input-type=module -e {shlex.quote(FILM)} "$WEB/app" {out} {shlex.quote(json.dumps(node_playwright.find(repo)[0]))}'),
        ("film", "film as mp4", stack and walk and film),
        ("iphone", "iPhone walk on the stack, filmed", stack and walk and phone and f'DEVICE="${{DEVICE:-agent}}"; export DEVICE; U=$(xcrun simctl list devices available | sed -n "s/^ *$DEVICE (\\([0-9A-F-]*\\)).*/\\1/p" | head -1); '
         f'[ -n "$U" ] || {{ echo "no simulator $DEVICE: references/ios-simulator.md, One warmed agent device"; exit 1; }}; DEVICE=$U {CAP} run --owner machine-prove --simulator "$U" --max-min 40 --wait-min 60 -- bash -c {shlex.quote(PHONE)}'),
        ("claude", "reader: Claude", f'claude -p "{ASK}" --allowedTools Read --add-dir "$OUT" < /dev/null | tee "$OUT/claude.said"; grep -qf "$OUT/word" "$OUT/claude.said"'),
        ("codex", "reader: Codex", f'codex exec --sandbox read-only -o "$OUT/codex.said" "{ASK}" < /dev/null; grep -qf "$OUT/word" "$OUT/codex.said"'),
    ]


def serve(repo, env, log):
    """The web app on the stack: its process and address, once it answers."""
    url = json.loads((repo / ".context/local-stack.json").read_text())["webUrl"]
    server = subprocess.Popen(["npm", "run", "local:web"], cwd=repo, env=env, stdout=log.open("w"), stderr=subprocess.STDOUT, start_new_session=True)
    until = time.time() + 300
    while server.poll() is None and time.time() < until:
        try:
            urllib.request.urlopen(url + "/app", timeout=120).read(1)
            return server, url
        except OSError:
            time.sleep(1)
    return server, url


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repo", type=lambda v: Path(v).resolve())
    parser.add_argument("--only", default="", help="names, by comma: web functions database stack browser film iphone claude codex")
    parser.add_argument("--out", type=lambda v: Path(v).resolve(), default=Path.home() / ".local/state/agents/machine-prove")
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "OUT": str(args.out), "LOCAL_WALK": "1", "LOCAL_PROD_SWITCHES": "0", "SUPABASE_SERVICE_KEY": "", "SUPABASE_ACCESS_TOKEN": "",
           "AGENT_DELEGATED_WORKER": "1"}  # the walk's own stubs, and no key of production
    (args.out / "word").write_text(secrets.token_hex(6) + "\n")
    rows, none, server, wanted = [], [], None, set(filter(None, args.only.split(",")))
    listed = [j for j in jobs(args.repo, args.out) if not wanted or j[0] in wanted]
    try:
        for name, kind, command in listed:
            if not command:
                none.append(kind)
                continue
            if name in ("browser", "iphone") and server is None:
                server, env["WEB"] = serve(args.repo, env, args.out / "server.log")
            start, log = time.time(), args.out / f"{name}.log"
            code = subprocess.run(["bash", "-c", "set -o pipefail; " + command], cwd=args.repo, env=env, stdout=log.open("w"), stderr=subprocess.STDOUT).returncode
            rows.append((("7b " if name == "stack" else "8 ") + kind, "FAIL" if code else "PASS", f"{time.time() - start:.0f} s", str(log)))
            print(f"{rows[-1][1]} {kind} {rows[-1][2]}", file=sys.stderr, flush=True)
    finally:
        if server and server.poll() is None:
            os.killpg(server.pid, signal.SIGTERM)
        if any(name == "stack" and command and "local:up" in command for name, _, command in listed):
            subprocess.run(f"npm run local:down; {CAP} stack-release --workspace {shlex.quote(str(args.repo))}", shell=True, cwd=args.repo, env=env, capture_output=True)
    table = "\n".join(["| kind of work | verdict | took | proof |", "|---|---|---|---|", *("| " + " | ".join(r) + " |" for r in rows)])
    (args.out / "pass-table.md").write_text(table + "\n")
    print(table + (f"\nNot in this repo or not on this machine: {', '.join(none)}" if none else ""))
    return int(not rows or any(r[1] == "FAIL" for r in rows))


if __name__ == "__main__":
    sys.exit(main())
