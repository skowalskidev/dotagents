#!/usr/bin/env python3
"""hooks/link-display.sh: a forgotten link is added to the shown reply; code, quotes and everything else stay."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE, FAILS = Path(__file__).resolve().parent, []
PR = "https://github.com/acme/app/pull/"


def check(ok, what):
    if not ok:
        FAILS.append(what)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:acme/app.git"], check=True)
        (Path(tmp) / "identity.json").write_text(json.dumps({"ticketUrls": {"ABC": "https://tracker.example/issue"}}))
        env = {k: v for k, v in os.environ.items() if k != "AGENT_DELEGATED_WORKER"}
        env.update(TMPDIR=tmp, AGENT_IDENTITY_FILE=str(Path(tmp) / "identity.json"))

        def show(delta, index=0, final=True, message="m1", cwd=repo, **more):
            payload = {"hook_event_name": "MessageDisplay", "message_id": message, "index": index, "final": final,
                       "delta": delta, "cwd": str(cwd)}
            r = subprocess.run([str(HERE / "link-display.sh")], input=json.dumps(payload), capture_output=True, text=True,
                               env={**env, **more}, timeout=20)
            check(r.returncode == 0, f"exit {r.returncode}: {r.stderr}")
            return json.loads(r.stdout)["hookSpecificOutput"]["displayContent"] if r.stdout.strip() else delta

        same = [
            "Nothing to link here.\n", f"[#1200]({PR}1200) is merged.\n", f"See {PR}1200 for it.\n", "Step #4 is next, rank #2 too.\n",
            "> the bot wrote #1200\n", "```\nfix #1200\n```\n", "`git show #1200` prints it.\n", "GPT-5 and UTF-8 are no tickets.\n",
            f"Reply `merge 1200` ([#1200]({PR}1200)).\n",
        ]
        for text in same:
            check(show(text) == text, f"changed: {text!r} -> {show(text)!r}")
        for text, want in (
                ("#1200 is merged, #1201 waits.\n", f"[#1200]({PR}1200) is merged, [#1201]({PR}1201) waits.\n"),
                ("other/lib#345 broke it.\n", "[other/lib#345](https://github.com/other/lib/pull/345) broke it.\n"),
                ("ABC-12 is done, XYZ-9 is not.\n", "[ABC-12](https://tracker.example/issue/ABC-12) is done, XYZ-9 is not.\n"),
                ("Still open with you: `merge 1200 1201` and `picks yes`.\n",
                 f"Still open with you: `merge 1200 1201` ([#1200]({PR}1200), [#1201]({PR}1201)) and `picks yes`.\n")):
            check(show(text) == want, f"{text!r} -> {show(text)!r}")
        # A code block that spans batches stays code, and the text after it is linked again.
        check(show("Run this:\n```sh\n", 0, False) == "Run this:\n```sh\n", "a fence alone changed")
        check(show("echo #1200\n", 1, False) == "echo #1200\n", "code of an earlier batch's fence was linked")
        check(show("```\n#1200 is next.\n", 2, True) == f"```\n[#1200]({PR}1200) is next.\n", "text after the fence was not linked")
        check(show("#1200\n", 0, True, message="m2") == f"[#1200]({PR}1200)\n", "another message inherited the fence")
        check(show("#1200\n", cwd=tmp) == "#1200\n", "a folder with no repository invented a link")
        check(show("#1200\n", AGENT_DELEGATED_WORKER="1") == "#1200\n", "a worker's reply paid for it")
        r = subprocess.run([str(HERE / "link-display.sh")], input="not json #1200", capture_output=True, text=True, env=env, timeout=20)
        check(r.returncode == 0 and not r.stdout, "broken input changed the reply")
        # Every batch waits for the hook: one without a reference must not start Python.
        fake = Path(tmp) / "bin"
        fake.mkdir()
        (fake / "python3").write_text(f"#!/bin/sh\ntouch {tmp}/started\n")
        (fake / "python3").chmod(0o755)
        show("Plain text with a `code` word and 3 numbers.\n", PATH=f"{fake}:{env['PATH']}")
        check(not (Path(tmp) / "started").exists(), "a batch without a reference started Python")
    settings = json.loads((HERE.parent / "settings.json").read_text())["hooks"].get("MessageDisplay") or []
    hooks = [h for group in settings for h in group["hooks"]]
    check([h["command"].endswith("/hooks/link-display.sh") and h.get("timeout", 10) <= 3 for h in hooks] == [True], f"wiring: {hooks}")
    print("\n".join(f"FAIL: {f}" for f in FAILS) or "link-display: PASS")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
