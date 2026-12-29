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
        git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid", *a],  # noqa: E731
                                        check=True, capture_output=True, text=True,
                                        env={**os.environ, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}).stdout.strip()
        # Fixed dates give the same commits each run: one of digits alone reads as a plain number and stays bare.
        git("commit", "-q", "--allow-empty", "-m", "pushed")
        pushed = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("commit", "-q", "--allow-empty", "-m", "local")
        local, page = git("rev-parse", "HEAD"), f"https://github.com/acme/app/commit/{pushed}"
        (Path(tmp) / "newest").mkdir()
        (Path(tmp) / "newest" / "acme_app.json").write_text("1300")
        (Path(tmp) / "identity.json").write_text(json.dumps({"ticketUrls": {"ABC": "https://tracker.example/issue"}}))
        env = {k: v for k, v in os.environ.items() if k != "AGENT_DELEGATED_WORKER"}
        env.update(AGENT_LINK_STATE=str(Path(tmp) / "newest"), AGENT_LINK_OFFLINE="1", TMPDIR=tmp, AGENT_IDENTITY_FILE=str(Path(tmp) / "identity.json"),
                   AGENT_ORCHESTRATOR_LOG=str(Path(tmp) / "log.jsonl"))

        def show(delta, index=0, final=True, message="m1", cwd=repo, session="", transcript="", **more):
            payload = {"hook_event_name": "MessageDisplay", "message_id": message, "index": index, "final": final,
                       "delta": delta, "cwd": str(cwd), **({"session_id": session} if session else {}),
                       **({"transcript_path": transcript} if transcript else {})}
            r = subprocess.run([str(HERE / "link-display.sh")], input=json.dumps(payload), capture_output=True, text=True,
                               env={**env, **more}, timeout=20)
            check(r.returncode == 0, f"exit {r.returncode}: {r.stderr}")
            return json.loads(r.stdout)["hookSpecificOutput"]["displayContent"] if r.stdout.strip() else delta

        same = [
            "Nothing to link here.\n", f"[#1200]({PR}1200) is merged.\n", f"See {PR}1200 for it.\n", "Step #4 is next, rank #2 too.\n",
            "> the bot wrote #1200\n", "```\nfix #1200\n```\n", "`git show #1200` prints it.\n", "GPT-5 and UTF-8 are no tickets.\n",
            f"Reply `merge 1200` ([#1200]({PR}1200)).\n",
            # A link that is there already stays, also to another page or repository; a number this repository has not reached is not its own.
            "[#1200](https://github.com/other/app/pull/1200/files) and [the fix #1200](https://example.com/x) are read.\n",
            "#2043 and PR 2043 are open there, reply `merge 2043`.\n", f"`run #1200 [x]({PR}1200) #1200` is code.\n",
            f"Not pushed yet: {local[:9]}, unknown: 1a2b3c4d5, number 1234567.\n", f"`git show {pushed[:9]}` prints it.\n",
            f"[{pushed[:9]}]({page}) is live, see {page}.\n", "PR 12 and PRs are words here.\n", f"[PRs 1200 and 1201]({PR}1200) are live.\n", "`PRs 1200, 1201 and 1202` is code.\n", "> PRs 1200 and 1201\n",
        ]
        for text in same:
            check(show(text) == text, f"changed: {text!r} -> {show(text)!r}")
        for text, want in (
                ("#1200 is merged, #1201 waits.\n", f"[#1200]({PR}1200) is merged, [#1201]({PR}1201) waits.\n"),
                (f"Landed in {pushed[:8]}, also `{pushed[:12]}`.\n", f"Landed in [{pushed[:8]}]({page}), also [`{pushed[:12]}`]({page}).\n"),
                ("PR 1200 waits, [x](https://example.com/1201) and #1201 too.\n",
                 f"[PR 1200]({PR}1200) waits, [x](https://example.com/1201) and [#1201]({PR}1201) too.\n"),
                # Every number of a list, 2026-12-24: only the first of three was a link.
                ("PRs 1200, 1201 and 1202 are live.\n", f"[PRs 1200]({PR}1200), [1201]({PR}1201) and [1202]({PR}1202) are live.\n"),
                ("PRs 1200, 1201, and 1202\n", f"[PRs 1200]({PR}1200), [1201]({PR}1201), and [1202]({PR}1202)\n"),
                ("PRs 1200 and 1201.\n", f"[PRs 1200]({PR}1200) and [1201]({PR}1201).\n"),
                ("Pull requests 1200/1201 wait.\n", f"[Pull requests 1200]({PR}1200)/[1201]({PR}1201) wait.\n"),
                ("PRs 1200-1205, PRs 1200–1205, PRs 1200 to 1205\n",
                 f"[PRs 1200]({PR}1200)-[1205]({PR}1205), [PRs 1200]({PR}1200)–[1205]({PR}1205), [PRs 1200]({PR}1200) to [1205]({PR}1205)\n"),
                ("PRs #1200, 1201 and 1202\n", f"[PRs #1200]({PR}1200), [1201]({PR}1201) and [1202]({PR}1202)\n"),
                (f"PRs [1200]({PR}1200), 1201\n", f"PRs [1200]({PR}1200), [1201]({PR}1201)\n"),
                ("PRs 1200, 1201 and 2043\n", f"[PRs 1200]({PR}1200), [1201]({PR}1201) and 2043\n"),
                ("PR 1200 and 300 users, PRs 1200 with 300 tests.\n",
                 f"[PR 1200]({PR}1200) and 300 users, [PRs 1200]({PR}1200) with 300 tests.\n"),
                ("other/lib#345 broke it.\n", "[other/lib#345](https://github.com/other/lib/pull/345) broke it.\n"),
                ("ABC-12 is done, XYZ-9 is not.\n", "[ABC-12](https://tracker.example/issue/ABC-12) is done, XYZ-9 is not.\n"),
                ("Still open with you: `merge 1200 1201` and `picks yes`.\n",
                 f"Still open with you: `merge 1200 1201` ([#1200]({PR}1200), [#1201]({PR}1201)) and `picks yes`.\n")):
            check(show(text) == want, f"{text!r} -> {show(text)!r}")
        # What got its link is noted for the daily count: which chat and which numbers, never the words.
        noted = Path(tmp) / "links-shown.jsonl"
        check(not noted.exists(), "a batch without a chat was noted")
        show(f"Secret words: #1200, [#1201]({PR}1201), #2043 and ABC-12.\n", session="chat-1")
        show("Nothing to link here, PRs.\n", session="chat-1")
        rows = [json.loads(x) for x in noted.read_text().splitlines()]
        check([(r["chat"], r["linked"]) for r in rows] == [("chat-1", ["#1200", "ABC-12"])], f"noted: {rows}")
        check(set(rows[0]) == {"at", "chat", "linked"} and noted.stat().st_mode & 0o777 == 0o600, f"more than counts kept: {rows}")
        noted.unlink()
        noted.mkdir()  # it cannot be written
        check(show("#1200\n", session="chat-1") == f"[#1200]({PR}1200)\n", "a note that cannot be kept cost the link")
        # A code block that spans batches stays code, and the text after it is linked again.
        check(show("Run this:\n```sh\n", 0, False) == "Run this:\n```sh\n", "a fence alone changed")
        check(show("echo #1200\n", 1, False) == "echo #1200\n", "code of an earlier batch's fence was linked")
        check(show("```\n#1200 is next.\n", 2, True) == f"```\n[#1200]({PR}1200) is next.\n", "text after the fence was not linked")
        check(show("#1200\n", 0, True, message="m2") == f"[#1200]({PR}1200)\n", "another message inherited the fence")
        check(show("#1200\n", cwd=tmp) == "#1200\n", "a folder with no repository invented a link")
        check(show("#1200\n", AGENT_DELEGATED_WORKER="1") == "#1200\n", "an agent-directed report is not reformatted")
        chat = Path(tmp) / 'human.jsonl'
        chat.write_text(''.join(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': text}}) + '\n'
                                for text in ('Read and do the brief in /tmp/fixture.md', 'link that PR for me')))
        check(show("#1200\n", AGENT_DELEGATED_WORKER="1", transcript=str(chat)) == show("#1200\n") != "#1200\n",
              'a later human input keeps human link formatting in a worker chat')
        r = subprocess.run([str(HERE / "link-display.sh")], input="not json #1200", capture_output=True, text=True, env=env, timeout=20)
        check(r.returncode == 0 and not r.stdout, "broken input changed the reply")
        (Path(tmp) / "newest" / "acme_app.json").unlink()
        check(show("#2043 is next.\n") == f"[#2043]({PR}2043) is next.\n", "with no saved newest number the session's own repository lost its link")
        # Ten commits in a slow repository: their links share one second, and the PR link still shows.
        slow = Path(tmp) / "slow"
        slow.mkdir()
        (slow / "git").write_text("#!/bin/sh\ncase \"$*\" in *rev-parse*|*for-each-ref*) sleep 0.6;; esac\nexec /usr/bin/git \"$@\"\n")
        (slow / "git").chmod(0o755)
        listed = " ".join(f"{pushed[:8 + i]}" for i in range(10))
        began = time.monotonic()
        shown = show(f"#1200 holds {listed}.\n", PATH=f"{slow}:{env['PATH']}")
        check(f"[#1200]({PR}1200)" in shown and time.monotonic() - began < 4, f"slow git took {time.monotonic() - began:.1f} s: {shown[:80]}")
        # Every batch waits for the hook: one without a reference must not start Python.
        fake = Path(tmp) / "bin"
        fake.mkdir()
        (fake / "python3").write_text(f"#!/bin/sh\ntouch {tmp}/started\n")
        (fake / "python3").chmod(0o755)
        show("Plain text with a `code` word and 3 numbers.\n", PATH=f"{fake}:{env['PATH']}")
        check(not (Path(tmp) / "started").exists(), "a batch without a reference started Python")
    for text, want in (("See #1200.\n", True), ("No reference.\n", False)):
        r = subprocess.run([str(HERE / "link-display.py"), "--check"], input=text, capture_output=True, text=True, cwd=HERE,
                           env={**os.environ, "AGENT_LINK_OFFLINE": "1", "AGENT_LINK_STATE": "/nonexistent"}, timeout=20)
        check(r.returncode == 0 and (r.stdout.strip() != "ok") == want, f"--check on {text!r}: {r.stdout!r} {r.stderr}")
        if want:
            check('#1200' in r.stdout, 'the manual draft check names the missing reference')
    settings = json.loads((HERE.parent / "settings.json").read_text())["hooks"].get("MessageDisplay") or []
    hooks = [h for group in settings for h in group["hooks"]]
    check([h["command"].endswith("/hooks/link-display.sh") and h.get("timeout", 10) <= 3 for h in hooks] == [True], f"wiring: {hooks}")
    print("\n".join(f"FAIL: {f}" for f in FAILS) or "link-display: PASS")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
