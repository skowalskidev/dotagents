#!/usr/bin/env python3
"""Asks that wait on an event, or on a named owner, resurface by themselves (no second ask store).

An ask clause lives in the intent ledger's newest reconcile note as one verdict line. A line still
`-> open:` names who carries it and, when it waits on an event, what fires it:

  - start the Reviewer once its skill lands -> open: start it | owner: t1 | when: landed:meta-reviewer

Events are written by what causes them, into one untracked log (state/obligation-events.jsonl):
  obligations.py event landed  --text "<branch> <sha> <changed paths>"   (bin/config-land-check.py, after a landing)
  obligations.py event ready   --text "<item>"                           (the Orchestrator, on a worker's READY)
  obligations.py event merged  --text "#<N> <title>"                     (whoever merged the PR)

  obligations.py due <ledger>   every open line of the newest reconcile whose trigger fired, or that names no
                                owner; exit 1 when any. hooks/intent-ledger.sh shows them on every prompt and
                                blocks hand-back on them (Simon, 2026-12-03: "fix the conflict to do that
                                automatically so that I don't have to ask you all the time about things I've
                                asked for in the past, which you forgot to do").

A trigger `when: <kind>:<token>` fires on an event of that kind whose text contains the token (case-insensitive).
An owned (delegated) clause is due once open longer than `within: <N>h` (default DEFAULT_WITHIN_H), its age
counted from the first reconcile that listed it. A delegated clause closes only on its owner's evidence: a
`-> done` line naming an owner must carry a sha, a #PR, or a link, else it stays due.

  obligations.py stats <ledger>...   the Ask coverage SLIs for delegated clauses (KPIS.md): unowned, fired and
                                     unactioned, open age p90 in hours, done in the last 24 h

Practice: Anthropic's long-running agent harness keeps a durable feature list and progress file that every
session re-reads (https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents); Temporal
records each workflow step in an event history so a workflow runs to completion
(https://docs.temporal.io/temporal). Here the ledger is that history and this sweep re-reads it on every prompt.
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

LOG = Path(os.environ.get("AGENT_OBLIGATION_EVENTS",
                          Path(__file__).resolve().parent.parent / "state" / "obligation-events.jsonl"))
KINDS = ("landed", "ready", "merged")
MAX_AGE_S = 14 * 86400
DEFAULT_WITHIN_H = 4
REGISTRY = LOG.parent / "obligation-ledgers.txt"
HEADING = re.compile(r"^## (\d{4}-\S+) · (\S+)")
DONE = re.compile(r"->\s*done\s*:", re.I)
EVIDENCE = re.compile(r"\b[0-9a-f]{7,40}\b|#\d+|https?://", re.I)
WITHIN = re.compile(r"\bwithin:\s*(\d+(?:\.\d+)?)\s*h", re.I)
FENCE = re.compile(r"^\s*(```|~~~)")
OPEN = re.compile(r"->\s*open\s*:", re.I)
OWNER = re.compile(r"\bowner:\s*([^|]+?)\s*(?:\||$)", re.I)
WHEN = re.compile(r"\bwhen:\s*(landed|ready|merged):\s*([^|]+?)\s*(?:\||$)", re.I)


def event(kind, text, path=LOG, now=None):
    if kind not in KINDS:
        raise SystemExit("kind is one of " + ", ".join(KINDS))
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"t": time.time() if now is None else now, "kind": kind, "text": text[:4000]}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return row


def events(path=LOG, now=None):
    now = time.time() if now is None else now
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if now - float(row.get("t", 0)) <= MAX_AGE_S:
                out.append(row)
    except OSError:
        pass
    return out


def _stamp(text):
    import datetime as dt
    try:
        return dt.datetime.strptime(text[:20].rstrip("Z") + "Z", "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def key(line):
    return re.sub(r"\W+", " ", line.split("->")[0]).strip().lower()


def reconciles(ledger_text):
    """[(epoch, [lines])] for every reconcile note, oldest first, outside fenced (quoted) prompt text."""
    fence, cur, out = False, None, []
    for line in ledger_text.splitlines():
        if FENCE.match(line):
            fence = not fence
            continue
        if fence:
            continue
        m = HEADING.match(line)
        if m:
            cur = (_stamp(m.group(1)), []) if m.group(2) == "reconcile" else None
            if cur:
                out.append(cur)
            continue
        if cur is not None and line.strip().startswith("-"):
            cur[1].append(line.strip())
    return out


def open_lines(ledger_text):
    """The `-> open:` lines of the newest reconcile note."""
    recs = reconciles(ledger_text)
    return [line for line in recs[-1][1] if OPEN.search(line)] if recs else []


def first_seen(ledger_text):
    seen = {}
    for stamp, lines in reconciles(ledger_text):
        for line in lines:
            seen.setdefault(key(line), stamp)
    return seen


def due(ledger_text, evts, now=None):
    """[(line, why)]: an open line whose trigger fired, that names no owner, or that is owned and older than its
    `within:`; and a delegated `done` line with no evidence."""
    now = time.time() if now is None else now
    recs = reconciles(ledger_text)
    if not recs:
        return []
    seen, out = first_seen(ledger_text), []
    for line in recs[-1][1]:
        owner = OWNER.search(line)
        if DONE.search(line):
            if owner and not EVIDENCE.search(line.split("->", 1)[1]):
                out.append((line, "done without the owner's evidence: add the sha, #PR or link"))
            continue
        if not OPEN.search(line):
            continue
        when = WHEN.search(line)
        if when:
            kind, token = when.group(1).lower(), when.group(2).strip().lower()
            hit = next((e for e in evts if e.get("kind") == kind and token in str(e.get("text", "")).lower()), None)
            if hit:
                out.append((line, f"fired: {kind} {str(hit['text'])[:80]}"))
                continue
        if not owner:
            out.append((line, "no owner: add `| owner: <terminal or session>`"))
            continue
        within = WITHIN.search(line)
        limit_h = float(within.group(1)) if within else DEFAULT_WITHIN_H
        start = seen.get(key(line))
        if start and not when and (now - start) / 3600 > limit_h:
            out.append((line, f"overdue: open {(now - start) / 3600:.1f} h, over {limit_h:g} h; check on its owner"))
    return out


def stats(texts, evts, now=None):
    """KPIS.md Ask coverage SLIs for delegated (owned) clauses across ledgers."""
    now = time.time() if now is None else now
    unowned = fired = done24 = 0
    ages = []
    for text in texts:
        recs = reconciles(text)
        if not recs:
            continue
        for line, why in due(text, evts, now):
            unowned += why.startswith("no owner")
            fired += why.startswith("fired")
        seen = first_seen(text)
        for line in recs[-1][1]:
            if OPEN.search(line) and OWNER.search(line) and seen.get(key(line)):
                ages.append((now - seen[key(line)]) / 3600)
        newest_done = {}
        for stamp, lines in recs:
            for line in lines:
                if DONE.search(line) and OWNER.search(line):
                    newest_done.setdefault(key(line), stamp)
        done24 += sum(1 for stamp in newest_done.values() if stamp and now - stamp <= 86400)
    ages.sort()
    p90 = round(ages[min(len(ages) - 1, int(0.9 * len(ages)))], 1) if ages else None
    return {"delegatedUnowned": unowned, "firedUnactioned": fired, "openDelegated": len(ages),
            "openAgeHoursP90": p90, "delegatedDoneLast24h": done24}


def register(ledger, path=None):
    path = REGISTRY if path is None else path
    try:
        known = set(path.read_text().splitlines())
    except OSError:
        known = set()
    if str(ledger) not in known:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(str(ledger) + "\n")


def registered(path=None):
    path = REGISTRY if path is None else path
    try:
        return [p for p in path.read_text().splitlines() if p and Path(p).exists()]
    except OSError:
        return []


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("event")
    e.add_argument("kind", choices=KINDS)
    e.add_argument("--text", required=True)
    d = sub.add_parser("due")
    d.add_argument("ledger")
    st = sub.add_parser("stats")
    st.add_argument("ledgers", nargs="*", help="default: every ledger the hooks registered")
    a = ap.parse_args(argv)
    if a.cmd == "event":
        print(json.dumps(event(a.kind, a.text)))
        return 0
    if a.cmd == "stats":
        texts = [Path(p).read_text(encoding="utf-8") for p in (a.ledgers or registered()) if Path(p).exists()]
        print(json.dumps(stats(texts, events())))
        return 0
    try:
        text = Path(a.ledger).read_text(encoding="utf-8")
    except OSError:
        return 0
    register(Path(a.ledger).resolve())
    rows = due(text, events())
    for line, why in rows:
        print(f"{line}   [{why}]")
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
