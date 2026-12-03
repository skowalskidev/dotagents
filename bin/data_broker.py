#!/usr/bin/env python3
"""The home machine answers a remote worker's one-off reads through its own connectors, CLI logins and signed-in
browser, so a task whose only Mac need is a read still runs on the worker (machine_allocator.py place --needs
brokers it) and remote machines stay credential-free (references/connectors-setup.md § Remote data requests).
This is the ONE request channel from a worker to the orchestrator; add a read kind here, never a second channel.

Read kinds (capability field): a connector capability (supabase.read, the connector_registry.py route),
browser.read (a signed-in page read in the orchestrator's browser: look, never click, submit, pay or sign in) and
cli.<tool>.read (a read through one of its CLI logins, e.g. cli.gh.read).

A remote session that needs a connector it lacks ends its turn with:

    DATA REQUEST:
    - capability: supabase.read | query: <the read> | answers: <the question it settles> | why: <the decision it informs>

  data_broker.py gate --task <id> --terminal <machine>/<tN> [--file F]   parse the block (stdin or F), verdict
                                                                         each read, log it; JSON out
  data_broker.py reply --task <id> --terminal <machine>/<tN> --file R    redact R, send it back with hc send
  data_broker.py count --task <id>                                       the hand-back line for that task

Verdicts: `run` (the orchestrator runs it through connector_registry.py on this machine), `refused` (a write, an
unknown capability, a credential ask), `deferred` (the production quiet window :20-:35) or `redirected` (a read
that only probed a secret's value: answered from code or the non-secret owner). A secret-value clause inside a
read (a digest, a hash compared to guesses, a listing with digests, a printed key) is cut out, refused and
noted in the task's notes.md (--notes); the rest of the read is gated as usual. Every existing gate
stays: read-only, spend approval for a billable read, a secret never echoed. Watch the remote space with
`hc wait <terminal>` (status) in the background while the task runs, then `hc read` for the line: no daemon.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "state", "data-requests.jsonl")
HEADER = "DATA REQUEST:"
QUIET = (20, 35)  # production quiet window, minutes past each hour
WRITE_CAP = re.compile(r"\b(write|send|post|deploy|delete|admin|mutate)\b|\.write\b", re.I)
WRITE_QUERY = re.compile(r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|upsert|merge\s+into"
                         r"|put|patch|post|send|publish|deploy)\b", re.I)
# A probe of a secret's VALUE: its digest, hash or checksum, a comparison against guessed values, a listing
# with digests, or printing a key. Even a hash comparison leaks the value one guess at a time, and the
# security classifier flags it as credential exploration (the fix for a delegated agent comparing a
# budget variable's digest to guessed values, 2026-12-01).
SECRET_VALUE = re.compile(
    r"\b(digest|hash(es|ed)?|sha-?\d*|md5|checksum|fingerprint)\b"
    r"|\bcompare\b[^.;]{0,60}\b(value|digest|hash)\b"
    r"|\b(print|show|echo|cat|reveal|dump)\b[^.;]{0,30}\b(key|secret|token|env(ironment)? var(iable)?s?|value of)\b"
    r"|\blist\b[^.;]{0,30}\bsecrets?\b", re.I)
REDIRECT = ("a secret's value, digest or hash is never read, compared or listed; the home machine answers the "
            "question from code or the non-secret owner instead (e.g. the owning service's own config-drift row)")
CREDENTIAL_ASK = re.compile(r"\b(tokens?|api[ _-]?keys?|passwords?|secrets?|credentials?|private keys?|\.env)\b"
                            r"|export-credentials|--show-token|\bauth\s+(token|status\s+(-t|--show-token))", re.I)
REDACT = [
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[email]"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|github_pat|xox[abpr]|AKIA)[A-Za-z0-9_-]{8,}\b"), "[secret]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[secret]"),
    # a secret-named field's value in JSON, YAML, env or key=value form, whatever its shape
    (re.compile(r"(?i)([\"']?\b[\w.-]*(password|passwd|secret|token|api[_-]?key|private[_-]?key|credential)s?[\w.-]*[\"']?"
                r"\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,}]+)"), r"\1[secret]"),
    (re.compile(r"\b[0-9a-f]{40,}\b", re.I), "[secret]"),
    (re.compile(r"(?<![A-Za-z0-9/+])[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])"), "[secret]"),  # AWS secret access key shape
    (re.compile(r"(?<![\w.])\+?\d[\d\s().-]{8,}\d\b"), "[phone]"),
]


def _now():
    return dt.datetime.now(dt.timezone.utc)


def parse(text: str) -> list:
    """The reads in the LAST 'DATA REQUEST:' block: one '- capability: ... | query: ... | answers: ... | why: ...'
    line each, up to the first blank line."""
    at = (text or "").rfind(HEADER)
    if at < 0:
        return []
    reqs = []
    for line in text[at + len(HEADER):].splitlines()[1:] if "\n" in text[at:] else []:
        if not line.strip():
            if reqs:
                break
            continue
        if not line.lstrip().startswith("-"):
            break
        fields = {}
        for part in line.lstrip()[1:].split("|"):
            key, _, value = part.partition(":")
            fields[key.strip().lower()] = value.strip()
        reqs.append({k: fields.get(k, "") for k in ("capability", "query", "answers", "why")})
    return reqs


def split_secret(query: str) -> tuple:
    """(the query without its secret-value clauses, [the refused clauses]). Clauses split on ';' and ' and '."""
    parts = [p.strip() for p in re.split(r";|\band\b", query or "") if p.strip()]
    probe = [p for p in parts if SECRET_VALUE.search(p)]
    keep = [p for p in parts if not SECRET_VALUE.search(p)]
    return (" and ".join(keep) if probe else (query or "")), probe


def verdict(req: dict, known=lambda cap: True, now=None) -> tuple:
    now = now or _now()
    cap, query = req.get("capability", ""), req.get("query", "")
    if not cap or not query or not req.get("answers"):
        return "refused", "each read needs a capability, a query and what it answers"
    if CREDENTIAL_ASK.search(query) or CREDENTIAL_ASK.search(cap):
        return "refused", "a credential is never sent to a remote machine"
    if WRITE_CAP.search(cap) or WRITE_QUERY.search(query):
        return "refused", "read-only: a write runs only on Simon's own ask, from the home machine"
    if kind_reason(req):
        return "refused", kind_reason(req)
    if not known(cap):
        return "refused", f"no route for {cap} on the home machine either"
    if QUIET[0] <= now.minute <= QUIET[1]:
        return "deferred", "production quiet window :%d-:%d; it runs at :%d" % (QUIET[0], QUIET[1], QUIET[1] + 1)
    return "run", "read-only; run it through connector_registry.py on this machine"


BROWSER_ACTION = re.compile(r"\b(click|submit|buy|purchase|pay|checkout|sign[ -]?(in|up)|log[ -]?in|fill|type|upload"
                            r"|accept|confirm|subscribe)\b", re.I)
CLI_READ = re.compile(r"^cli\.([a-z0-9-]+)\.read$")
# A CLI read is allowed only as a known read subcommand (an allowlist: write verbs are too many to block).
# A CLI read is judged by its COMMAND words, never words anywhere in the query: the first read verb among the first
# three non-flag tokens (after the tool name) decides, so `gh run view 123` reads and `gh issue edit 5 --title status`
# does not. `gh api` reads only as a GET with no fields.
CLI_READ_VERBS = {"list", "ls", "view", "show", "status", "get", "describe", "diff", "checks", "log", "logs", "search",
                  "info", "whoami"}
CLI_WRITE_FLAG = re.compile(r"(^|\s)(-X|--method)\s*=?\s*(?!GET\b)\w+|(^|\s)(-f|-F|--field|--raw-field|--input)(\s|=)", re.I)


def cli_is_read(tool: str, query: str) -> bool:
    words = [w for w in (query or "").split() if not w.startswith("-")]
    if words and words[0] == tool:
        words = words[1:]
    if words[:1] == ["api"]:
        return not CLI_WRITE_FLAG.search(query)
    head = [w.lower() for w in words[:3]]
    return any(w in CLI_READ_VERBS for w in head) and not CLI_WRITE_FLAG.search(query)


def kind_reason(req: dict):
    """A refusal reason for a browser or CLI read that would act rather than read, else None."""
    cap, query = req.get("capability", ""), req.get("query", "")
    if cap == "browser.read" and BROWSER_ACTION.search(query):
        return "browser.read only looks at a signed-in page; an action (click, submit, pay, sign in) needs Simon's own ask"
    m = CLI_READ.match(cap)
    if m and not cli_is_read(m.group(1), query):
        return "cli reads run only a read subcommand (list, view, status, get, diff, logs ...); anything else needs Simon's own ask"
    return None


def registry_knows(cap: str) -> bool:
    """A browser read and a CLI read are known when this machine has the browser or that CLI's login; a connector
    capability when connector_registry.py resolves it."""
    import host_platform
    if cap == "browser.read":
        return bool(host_platform.probe()["capabilities"].get("chrome"))
    m = CLI_READ.match(cap)
    if m:
        return m.group(1) in host_platform.inventory()["logins"]
    p = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "connector_registry.py"),
                        "resolve", cap], capture_output=True, text=True, timeout=30)
    return p.returncode == 0 and bool(p.stdout.strip())


def redact(text: str) -> str:
    for pattern, mask in REDACT:
        text = pattern.sub(mask, text)
    return text


def _log(rows: list, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def note(notes: str, at: str, task: str, terminal: str, refused: list) -> None:
    """One line per refused secret-value clause in the task's notes.md: what was refused and why."""
    if not notes or not refused:
        return
    with open(notes, "a") as fh:
        for part in refused:
            fh.write("- %s data request from %s (%s): refused \"%s\": %s\n" % (at, terminal, task, part, REDIRECT))


def gate(text: str, task: str, terminal: str, path: str = LOG, known=registry_knows, now=None,
         notes: str = "notes.md") -> list:
    """Each read with its verdict. A secret-value clause is cut out and refused (noted in notes.md); the rest
    of the read is gated as usual, and a read that was nothing but the probe becomes `redirected`: its
    question is answered from code or the non-secret owner."""
    at = (now or _now()).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for req in parse(text):
        rest, refused = split_secret(req.get("query", ""))
        if refused and not rest:
            row = dict(req, verdict="redirected", reason=REDIRECT)
        else:
            v, why = verdict(dict(req, query=rest), known, now)
            row = dict(req, query=rest, verdict=v, reason=why)
            if refused:
                row["reason"] = why + "; refused the secret-value part: " + REDIRECT
        if refused:
            row["refused"] = refused
        note(notes, at, task, terminal, refused)
        out.append(row)
    _log([dict(r, t="request", at=at, task=task, terminal=terminal) for r in out], path)
    return out


def reply(task: str, terminal: str, body: str, path: str = LOG, send=None) -> str:
    text = "DATA RESULT (from the home machine; secrets and personal data redacted):\n" + redact(body)
    (send or (lambda t, m: subprocess.run(["hc", "send", t, m], check=True)))(terminal, text)
    _log([{"t": "reply", "at": _now().strftime("%Y-%m-%dT%H:%M:%SZ"), "task": task, "terminal": terminal}], path)
    return text


def count(task: str, path: str = LOG) -> str:
    rows = []
    if os.path.exists(path):
        with open(path) as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
    asked = [r for r in rows if r.get("t") == "request" and r.get("task") == task]
    ran = [r for r in asked if r.get("verdict") == "run"]
    if not asked:
        return "used the home machine for 0 data requests"
    lines = ["used the home machine for %d data requests" % len(ran)]
    lines += ["- %s: %s (%s)" % (r["capability"], r["answers"], r["verdict"]) for r in asked]
    return "\n".join(lines)


def main(argv: list) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate")
    g.add_argument("--task", required=True)
    g.add_argument("--terminal", required=True)
    g.add_argument("--file")
    g.add_argument("--notes", default="notes.md", help="the task's notes file; each refused secret-value part is noted")
    r = sub.add_parser("reply")
    r.add_argument("--task", required=True)
    r.add_argument("--terminal", required=True)
    r.add_argument("--file", required=True)
    c = sub.add_parser("count")
    c.add_argument("--task", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "gate":
        text = open(a.file).read() if a.file else sys.stdin.read()
        print(json.dumps(gate(text, a.task, a.terminal, notes=a.notes), indent=2))
    elif a.cmd == "reply":
        reply(a.task, a.terminal, open(a.file).read())
        print("sent to %s" % a.terminal)
    else:
        print(count(a.task))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
