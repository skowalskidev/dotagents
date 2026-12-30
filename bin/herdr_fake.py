#!/usr/bin/env python3
"""The one stand-in for Herdr in tests: a small `hc` that keeps its terminals in a JSON file.

  with herdr_fake.Herdr(terminals=[{"address": "t1", "name": "worker"}]) as fake:
      herdr.send("t1", "hello")          # any code under test that calls bin/herdr.py, in this process or a child
      fake.calls                         # [["send", "--json", "--", "t1", "hello"]]
      fake.sent                          # [("t1", "hello")]

It answers as `hc` 0.1.23 does: JSON on stdout, `{"error": {kind, message, hint}}` on stderr, and Herdr's exit codes.
  refuse={"box/t3": ("denied", "...")}   that target refuses every verb with this kind
  hang={"send"}                          that verb never answers (for a timeout)
  replies={"exec": (0, "text", "")}      a canned (code, stdout, stderr) for a verb, or a list used in turn
HC_TERMINAL_ID is the caller's address, as in Herdr. Only for tests: nothing outside *.test.py imports it.
"""
import atexit
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

CODES = {"not_found": 3, "machine_unknown": 4, "needs_target": 7, "blocked": 9, "status_mismatch": 10, "finished": 11}


class Herdr:
    def __init__(self, terminals=(), machines=(), refuse=None, hang=(), replies=None):
        self.start = {"terminals": [{"state": "live", "labels": {}, "turn": 0, **t} for t in terminals],
                      "machines": list(machines), "refuse": refuse or {}, "hang": sorted(hang),
                      "replies": replies or {}, "calls": [], "sent": [], "next": 100}

    def __enter__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="herdr-fake-"))
        self.file = self.dir / "state.json"
        self.file.write_text(json.dumps(self.start))
        shim = self.dir / "hc"
        shim.write_text('#!/bin/sh\nexec "%s" "%s" "%s" "$@"\n' % (sys.executable, Path(__file__).resolve(), self.file))
        shim.chmod(0o755)
        self.old = {k: os.environ.get(k) for k in ("AGENTS_HERDR_BIN", "PATH")}
        os.environ["AGENTS_HERDR_BIN"] = str(shim)
        os.environ["PATH"] = f"{self.dir}{os.pathsep}{self.old['PATH'] or ''}"
        return self

    def __exit__(self, *exc):
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(self.dir, ignore_errors=True)

    @property
    def state(self):
        return json.loads(self.file.read_text())

    @property
    def calls(self):
        return self.state["calls"]

    @property
    def sent(self):
        return [tuple(x) for x in self.state["sent"]]


def quiet():
    """For a test that sends prompt events: no background reader of bin/reply_watch.py starts, from this process or a
    child. Call it at the top of the file; cut_off() does it too."""
    os.environ['REPLY_WATCH_SPAWN'] = 'off'


def cut_off(terminals=()):
    """For a test of code that can send: a stand-in `hc` with these terminals (none by default), a home, state folders
    and an empty role list of its own, for this process and every child, so a forgotten line reaches nothing live.
    Call it before importing the code under test. Returns the fake (`.sent`, `.calls`); it cleans up at exit."""
    fake = Herdr(terminals=terminals).__enter__()
    home = Path(tempfile.mkdtemp(prefix="cut-off-home-"))
    os.environ.update(HOME=str(home), AGENT_SEATS="[]", AGENT_DOOR_STATE=str(home / "door"),
                      WORKER_LIVENESS_STATE=str(home / "liveness"), AGENT_ORCHESTRATOR_LOG=str(home / "obs.jsonl"),
                      AGENT_IDENTITY_FILE=str(home / "identity.json"), GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                      GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
    os.environ.pop("HC_TERMINAL_ID", None)
    quiet()
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    atexit.register(fake.__exit__, None, None, None)
    return fake


def answer(s, args):
    """(exit code, stdout, error kind, message) for one call; changes the state in place."""
    verb, rest = args[0] if args else "", args[1:]
    canned = s["replies"].get(verb)
    if canned:
        if isinstance(canned[0], list):
            canned = canned.pop(0) if len(canned) > 1 else canned[0]
        return canned[0], canned[1], "", canned[2]
    if verb == "machine":
        return 0, json.dumps({"machines": s["machines"]}), "", ""
    if verb == "ls":
        want = [rest[i + 1].partition("=") for i, a in enumerate(rest) if a == "--label"]
        rows = [t for t in s["terminals"] if ("--all" in rest or t["state"] == "live")
                and all(str(t["labels"].get(k)) == v for k, _, v in want)]
        return 0, json.dumps({"terminals": [{k: v for k, v in t.items() if k != "labels"} for t in rows]}), "", ""
    if verb == "run":
        opts = {rest[i]: rest[i + 1] for i, a in enumerate(rest[:-1]) if a in ("--on", "--name", "--parent", "--cwd")}
        address = ("%s/" % opts["--on"] if "--on" in opts else "") + "t%d" % s["next"]
        s["next"] += 1
        row = {"address": address, "name": opts.get("--name"), "parent": opts.get("--parent") or
               os.environ.get("HC_TERMINAL_ID"), "state": "live", "labels": {}, "turn": 0,
               "argv": rest[rest.index("--") + 1:] if "--" in rest else []}
        s["terminals"].append(row)
        return 0, json.dumps(row), "", ""
    if verb == "exec":
        return 0, "", "", ""
    cut = rest.index("--") if "--" in rest else len(rest)  # after a bare -- everything is text, dashes included
    plain = [a for a in rest[:cut] if not a.startswith("--")] + rest[cut + 1:]
    target = plain[0] if plain else os.environ.get("HC_TERMINAL_ID", "")
    if target in s["refuse"]:
        kind, message = s["refuse"][target]
        return CODES.get(kind, 1), "", kind, message
    t = next((t for t in s["terminals"] if target in (t["address"], t.get("name"))), None)
    if t is None:
        return 3, "", "not_found", 'no terminal "%s"' % target
    if verb == "send":
        if t.get("status") == "blocked" and "--force" not in rest:
            return 9, "", "blocked", "it is waiting for a person"
        s["sent"].append([t["address"], plain[1]])
        return 0, json.dumps({"started": True, "status": t.get("status"), "turn": t["turn"]}), "", ""
    if verb == "label":
        for pair in plain[1:]:
            k, _, v = pair.partition("=")
            t["labels"][k] = v
            if not v:
                del t["labels"][k]
    elif verb == "kill":
        t["state"] = "finished"
    elif verb == "rm":
        s["terminals"].remove(t)
    elif verb == "read":
        return 0, json.dumps({"complete": True, "how": "screen", "text": t.get("screen", "")}), "", ""
    return 0, json.dumps(t), "", ""


def main(argv):
    path, args = Path(argv[0]), argv[1:]
    lock = path.with_suffix(".lock")
    while True:  # parallel callers: one at a time, by an exclusive create
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            break
        except FileExistsError:
            time.sleep(0.005)
    try:
        s = json.loads(path.read_text())
        s["calls"].append(args)
        hang = bool(args) and args[0] in s["hang"]
        code, out, kind, message = (0, "", "", "") if hang else answer(s, args)
        path.write_text(json.dumps(s))
    finally:
        lock.unlink()
    if hang:
        time.sleep(60)
    sys.stdout.write(out)
    if kind:
        print(json.dumps({"error": {"kind": kind, "message": message, "hint": ""}}), file=sys.stderr)
    elif message:
        sys.stderr.write(message)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
